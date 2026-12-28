# hotfrog

## Reporting Bugs to the Bug Loop

This project uses a local bug inbox (`.bugs/`) drained by a fixer loop (`/bugloop`).
Any agent that finds a bug it is not going to fix right now should file it there
instead of leaving it in chat:

```bash
python ~/.claude/skills/bugloop/scripts/bugloop.py add "one-line symptom" \
  --source claude-session \
  --context '{"file":"src/server/X.luau","line":123,"repro":"...","expected":"...","actual":"..."}'
```

- `--context` is free-form JSON; include the file and line, a repro, and expected vs actual.
- `--log path` attaches the tail of a log file. `--reopen b-...` links to an earlier entry.
- Equivalent HTTP: `POST http://127.0.0.1:8644/` with `{"note","source","context","log"}`
  (contract in `~/.claude/skills/bugloop/templates/CONTRACT.md`). Falls back to the CLI if
  the listener is down; the CLI never needs it.
- Do not edit `.bugs/inbox.jsonl` by hand. Read `.bugs/done.md` before filing to avoid
  duplicates. Dashboard for humans: `http://127.0.0.1:8644/`.

## Publishing (owner asks to publish / push live)

**Authority.** When the owner asks to publish or push live, that request is the authorization. Run
every step below end to end: do not ask again, and do not owe the publish to the owner. The owner's
words go in `--owner-request`. A publish nobody asked for is not authorised, and finishing or
committing a fix is not a request. Stop only at a step marked **stop**, and then report what is and
is not live.

Hot Frog is one place, `114911935371092`, and it holds things that are not in this repo (Baseplate,
Lighting, chat settings, one player per server). Never upload a `rojo build`: it would drop them.
What ships is a saved version N: the live version with this checkout's scripts put in.

1. **Clean tree.** Commit everything under the synced paths of `default.project.json`. Untracked and
   ignored files there count too. **Stop** if the uncommitted work is not yours to commit.
2. **Make version N, no Studio needed.** `python tools/publish_place.py --build-from-live --save
   --confirm 114911935371092` puts HEAD's script sources into a copy of the live version, saves it
   without publishing and prints N. Go to step 4.
   - Nothing to build: live already holds HEAD's code. Go to step 6, which also finds old servers that
     a failed publish left running.
   - Already saved as version N by this tool: go to step 4 with that N.
   - A newer version this tool did not make: unshipped Studio work, probably the owner's. **Stop** and
     name the version, unless you saved it yourself in step 3; then go to step 4 with it, and if that
     refuses it, repeat step 3.
3. **Only if step 2 refuses with "Use the Studio route"** (a file was added, removed or renamed, or a
   property changed), or fails twice for another reason, make N in Studio.
   This needs an unlocked PC: while Windows is locked Studio draws no frames and Rojo stays
   NotConnected. Use the `Roblox_Studio` MCP instance whose place is
   `114911935371092`, in Edit; connect Rojo as `.bugs/README.md` describes (port 34873,
   `tools/rojo_reconnect.py status`); MCP `save_place` saves without publishing, note its N.
   **Stop** if this fails too, or if the owner is playing or editing in that window.
4. **Dry run.** `python tools/publish_place.py --source-version N`. It changes nothing and prints
   every reason it `would refuse`:
   - Code that does not equal HEAD: HEAD moved, or Rojo had not synced. Make a new N.
   - Place content outside Rojo that differs from live: undo it in Studio and save again. Use
     `--accept-place-changes "<why>"` only if the owner wants that change shipped; otherwise **stop**.
5. **Publish.** Run it once and wait for it to end. Retries can take 15 minutes, longer than a
   10 minute foreground tool call, so start it as a background task and never start a second one:
   ```bash
   python tools/publish_place.py --source-version N --publish --confirm 114911935371092 \
     --owner-request "<the owner's words>"
   ```
   It repeats every check, uploads version N's exact bytes, reads the live version back, compares its
   code with HEAD, closes servers on older versions (their players are disconnected) and waits until
   none is left. On exit 1, read the last lines: they say what is live.
   - `NOT CONFIRMED LIVE`: go to step 6. Publish again only if it exits 3.
   - `NOT VERIFIED`: go to step 6. **Stop** if it exits 3.
   - Old servers not closed: `python tools/publish_place.py --restart-servers --confirm 114911935371092`.
6. **Done-check.** `python tools/publish_place.py --check-live`; the publish is done only at exit 0.
   - 0: the live code equals HEAD and no server runs an older version. Report the live version, the
     commit, the previous version and the server line.
   - 3: the live code differs from HEAD.
   - 4: the live code equals HEAD, but older servers run or could not be listed. Run the
     `--restart-servers` command it prints, then this check again. **Stop** if it still exits 4.
   - 1: the check itself failed. Run it again.

**Rollback.** The publish prints the previous version. To go back by tool, `git revert` the bad
commits and run this procedure again. The quicker way needs the owner's login: Creator Dashboard >
the place > Version History > restore the previous version, then `--restart-servers` as above.

**Not covered.** The tool compares things outside Rojo by path, class, script source and a list of
service properties; it does not notice a moved or recoloured Baseplate. The restore in Version
History cannot be done with the project's API key.
