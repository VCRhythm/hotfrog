#!/usr/bin/env python3
"""publish_place.py: publish a saved version of Hot Frog to players, or refuse.

    python tools/publish_place.py --check-live
    python tools/publish_place.py --build-from-live                  # dry run, changes nothing
    python tools/publish_place.py --build-from-live --save --confirm 114911935371092
    python tools/publish_place.py --source-version N                 # dry run, changes nothing
    python tools/publish_place.py --source-version N --publish --confirm 114911935371092 \\
        --owner-request "<the owner's words>"
    python tools/publish_place.py --restart-servers --confirm 114911935371092

The procedure around it is AGENTS.md > Publishing. It never uploads a `rojo build`: the live place
holds things the Rojo project does not (Baseplate, Lighting, chat settings, one player per server).
It takes a saved version N, checks it, and uploads those same bytes. N comes from one of two places:
  - --build-from-live --save (no Studio): the live version's own bytes with only the sources of the
    scripts that differ from HEAD replaced (rbx_binary.py), saved without publishing. It refuses when
    anything but script source differs (a new, removed or renamed file, a class, a property), and when
    a version newer than live exists that this tool did not make: that is unshipped Studio work;
  - Studio with Rojo synced, saved by save_place, which handles those too.

Checked before an upload:
  - nothing under a Rojo-synced path differs from HEAD, untracked and ignored files included;
  - N is newer than the live version;
  - in version N (read by Luau execution) everything under a Rojo-managed folder equals HEAD, both
    ways: path and class, script source, Enabled and RunContext, and the properties and attributes
    that a .model.json or default.project.json sets;
  - everything outside those folders equals the live version by path, class and script source, plus
    the SERVICE_PROPS below. Other properties there (a moved Baseplate) are NOT compared.
Only the services in SERVICES are read. PrimaryPart (a Rojo reference attribute) is not checked.

Exit codes: 0 fine, 1 failed or refused, 2 wrong arguments. --check-live also: 3 the live code differs
from HEAD, 4 the live code equals HEAD but servers on an older version run, or cannot be listed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
import tarfile
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

import requests

import luau_exec
import rbx_binary
import roblox_web

ROOT = Path(__file__).resolve().parent.parent
PROJECT = "default.project.json"
MACHINE_LOCAL = "bugloop/Config.luau"  # may be git-ignored and still ship
UNIVERSE = 10767103340
PLACE = 114911935371092
API = "https://apis.roblox.com"
RETRY_DELAYS = (30, 60, 120, 240)  # seconds before each foreground retry of a busy upload
RESTART_WAIT = 180  # seconds to wait for old-version servers to close
CODE_DIFFERS, OLD_SERVERS = 3, 4  # --check-live exit codes; argparse uses 2
RESTART_COMMAND = f"python tools/publish_place.py --restart-servers --confirm {PLACE}"

SCRIPT_CLASSES = ("Script", "LocalScript", "ModuleScript")
SERVICES = ("Workspace", "Players", "Lighting", "MaterialService", "ReplicatedFirst", "ReplicatedStorage",
            "ServerScriptService", "ServerStorage", "StarterGui", "StarterPack", "StarterPlayer", "Teams",
            "SoundService", "TextChatService", "Chat", "LocalizationService", "TestService", "HttpService")
SERVICE_PROPS = {
    "Workspace": "Gravity FallenPartsDestroyHeight StreamingEnabled SignalBehavior GlobalWind AirDensity",
    "Players": "MaxPlayers PreferredPlayers RespawnTime CharacterAutoLoads",
    "Lighting": "Ambient OutdoorAmbient Brightness ClockTime GeographicLatitude GlobalShadows FogStart FogEnd "
                "FogColor ExposureCompensation EnvironmentDiffuseScale EnvironmentSpecularScale",
    "StarterGui": "ScreenOrientation ShowDevelopmentGui",
    "StarterPlayer": "CameraMode CameraMinZoomDistance CameraMaxZoomDistance CharacterWalkSpeed "
                     "CharacterJumpPower CharacterUseJumpPower DevTouchMovementMode DevComputerMovementMode",
    "SoundService": "RespectFilteringEnabled AmbientReverb DistanceFactor RolloffScale",
    "TextChatService": "ChatVersion CreateDefaultTextChannels CreateDefaultCommands",
    "HttpService": "HttpEnabled",
}

# Returns "path<TAB>class<TAB>hash" lines and the wanted properties. Names and strings are escaped to
# ASCII: a task whose return value is not valid UTF-8 never finishes.
READ_PLACE = r"""
local Http, Encoding = game:GetService("HttpService"), game:GetService("EncodingService")
local request = Http:JSONDecode([==[@REQUEST@]==])
local function clean(s)
	return (s:gsub("[/\\%c\128-\255]", function(c) return string.format("\\x%02X", c:byte()) end))
end
local function sha(source)
	local h = Encoding:ComputeBufferHash(buffer.fromstring((source:gsub("\r\n", "\n"))), Enum.HashAlgorithm.Sha256)
	local t = {}
	for i = 0, buffer.len(h) - 1 do t[#t + 1] = string.format("%02x", buffer.readu8(h, i)) end
	return table.concat(t)
end
local function encode(v)
	local t = typeof(v)
	if t == "number" then return if v ~= v or math.abs(v) == math.huge then tostring(v) else v end
	if t == "boolean" then return v end
	if t == "EnumItem" then return v.Name end
	if t == "Vector3" then return { v.X, v.Y, v.Z } end
	if t == "Vector2" then return { v.X, v.Y } end
	if t == "CFrame" then return { v:GetComponents() } end
	if t == "Color3" then return { v.R, v.G, v.B } end
	return clean(tostring(v))
end
local items, found = {}, {}
local function visit(inst, path)
	local class, hash = inst.ClassName, ""
	if inst:IsA("BaseScript") then
		if not inst.Enabled then class ..= " (disabled)" end
		if inst.RunContext ~= Enum.RunContext.Legacy then class ..= " (RunContext " .. inst.RunContext.Name .. ")" end
	end
	if inst:IsA("LuaSourceContainer") then hash = sha(inst.Source) end
	items[#items + 1] = path .. "\t" .. class .. "\t" .. hash
	found[path] = inst
	for _, child in inst:GetChildren() do visit(child, path .. "/" .. clean(child.Name)) end
end
for _, name in request.services do visit(game:GetService(name), name) end
local props = {}
for path, names in request.props do
	local inst, values = found[path], {}
	for _, name in names do
		local ok, value = pcall(function()
			return if name:sub(1, 1) == "@" then inst:GetAttribute(name:sub(2)) else inst[name]
		end)
		values[#values + 1] = if ok then encode(value) else "<unreadable>"
	end
	props[path] = values
end
return Http:JSONEncode({ version = game.PlaceVersion, items = items, props = props })
"""


class PublishError(Exception):
    pass


Item = tuple[str, str, str]  # path, class, sha256 of the source ("" for a non-script)


def say(*parts: object) -> None:
    print(*parts, flush=True)


def reason(exc: BaseException) -> str:
    """What went wrong, for a message. A requests error can hold a signed link, so only its type is shown."""
    if isinstance(exc, (PublishError, rbx_binary.RbxError)):
        return str(exc)
    return type(exc).__name__ + ("" if isinstance(exc, requests.RequestException) else f": {exc}")


# --- the commit: what the Rojo-managed folders should hold ---------------------------------------


def git(*args: str, index: Path | None = None) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    if index:
        env["GIT_INDEX_FILE"] = str(index)
    # core.ignorecase (the Windows default) hides a case-only rename, which renames the instance.
    proc = subprocess.run(["git", "-c", "core.ignorecase=false", *args], cwd=ROOT, env=env, capture_output=True)
    if proc.returncode:
        raise PublishError(f"git {args[0]} failed: {proc.stderr.decode(errors='replace').strip()[:300]}")
    return proc.stdout


def project_nodes(project: dict[str, Any]) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    """({managed root: its $path}, {instance path: its $properties}) of a Rojo project."""
    roots: dict[str, str] = {}
    props: dict[str, dict[str, Any]] = {}

    def walk(node: dict[str, Any], path: str) -> None:
        if "$path" in node:
            roots[path] = node["$path"]
        if node.get("$properties"):
            props[path] = node["$properties"]
        for name, child in node.items():
            if not name.startswith("$"):
                walk(child, f"{path}/{name}" if path else name)

    walk(project["tree"], "")
    return roots, props


def dirty_files(status: str) -> list[str]:
    """Paths in `git status --porcelain -z --no-renames --ignored` output, bar the machine-local file."""
    entries = [(e[:2], e[3:]) for e in status.split("\0") if len(e) > 3]
    return sorted(path for xy, path in entries if not (xy == "!!" and path == MACHINE_LOCAL))


def uncommitted() -> list[str]:
    """Files under the synced paths that differ from HEAD. Uses a throwaway index, so neither what is
    staged nor another session's index changes the answer, and the repo's own index is not written."""
    roots, _ = project_nodes(json.loads((ROOT / PROJECT).read_text(encoding="utf-8")))
    with tempfile.TemporaryDirectory() as tmp:
        index = Path(tmp) / "index"
        git("read-tree", "HEAD", index=index)
        out = git("status", "--porcelain", "-z", "--no-renames", "--untracked-files=all", "--ignored=matching",
                  "--", PROJECT, *sorted(set(roots.values())), index=index)
    return dirty_files(out.decode("utf-8", errors="replace"))


def clean(name: str | bytes) -> str:
    """The Luau `clean` above."""
    data = name.encode("utf-8") if isinstance(name, str) else name
    return "".join(f"\\x{b:02X}" if b in b"/\\" or b < 32 or b >= 127 else chr(b) for b in data)


def source_hash(data: bytes) -> str:
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def plain(value: Any) -> Any:
    """A .model.json value without its optional {"Type": value} wrapper."""
    return next(iter(value.values())) if isinstance(value, dict) and len(value) == 1 else value


def model_props(node: dict[str, Any], path: str, out: dict[str, dict[str, Any]]) -> None:
    values = {k: plain(v) for k, v in (node.get("properties") or {}).items()}
    # Rojo_* attributes are Rojo's own references, not data.
    values |= {"@" + k: plain(v) for k, v in (node.get("attributes") or {}).items() if not k.startswith("Rojo_")}
    if values:
        out[path] = values
    for child in node.get("children") or []:
        model_props(child, f"{path}/{clean(child.get('name') or child['className'])}", out)


def expected(texts: dict[str, bytes] | None = None) -> tuple[list[str], list[Item], dict[str, dict[str, Any]]]:
    """(managed roots, instances, properties) that HEAD's files make, from an export of HEAD, so
    edits another session makes meanwhile cannot leak in. TEXTS, if given, receives each script's source."""
    with tempfile.TemporaryDirectory() as tmp:
        top = Path(tmp).resolve()
        roots, props = project_nodes(json.loads(git("show", f"HEAD:{PROJECT}")))
        tar = top / "head.tar"
        tracked = git("ls-tree", "-r", "-z", "--name-only", "HEAD").decode("utf-8").split("\0")
        specs = [p for p in set(roots.values()) if any(t == p or t.startswith(p + "/") for t in tracked)]
        git("archive", "--format=tar", f"--output={tar}", "HEAD", PROJECT, *specs)
        with tarfile.open(tar) as archive:
            archive.extractall(top, filter="data")
        if not (top / MACHINE_LOCAL).exists() and (ROOT / MACHINE_LOCAL).exists():
            (top / MACHINE_LOCAL).write_bytes((ROOT / MACHINE_LOCAL).read_bytes())
        proc = subprocess.run(["rojo", "sourcemap", str(top / PROJECT), "--include-non-scripts", "--absolute"],
                              cwd=ROOT, capture_output=True)
        if proc.returncode:
            raise PublishError(f"rojo sourcemap failed: {proc.stderr.decode(errors='replace').strip()[:300]}")
        items: list[Item] = []

        def walk(node: dict[str, Any], path: str) -> None:
            files = [top / f for f in node.get("filePaths") or []]
            digest = ""
            if node["className"] in SCRIPT_CLASSES:
                sources = [f for f in files if f.suffix in (".luau", ".lua")]
                if len(sources) != 1:
                    raise PublishError(f"{path}: cannot tell which file is its source ({len(sources)} candidates)")
                text = sources[0].read_bytes().replace(b"\r\n", b"\n")
                digest = source_hash(text)
                if texts is not None:
                    texts[path] = text
            for file in files:
                if file.name.endswith(".model.json"):
                    model_props(json.loads(file.read_text(encoding="utf-8")), path, props)
            if under(path, roots):
                items.append((path, node["className"], digest))
            for child in node.get("children") or []:
                walk(child, f"{path}/{clean(child['name'])}" if path else clean(child["name"]))

        walk(json.loads(proc.stdout) | {"filePaths": []}, "")
    return list(roots), items, props


# --- comparisons ---------------------------------------------------------------------------------


def under(path: str, roots: Iterable[str]) -> bool:
    return any(path == r or path.startswith(r + "/") for r in roots)


def diff_items(want: Iterable[Item], got: Iterable[Item], missing: str, extra: str) -> list[str]:
    """One line per path where WANT and GOT differ, duplicates of a path included."""
    sides: list[dict[str, Counter]] = []
    for items in (want, got):
        by_path: dict[str, Counter] = defaultdict(Counter)
        for path, cls, digest in items:
            by_path[path][(cls, digest)] += 1
        sides.append(by_path)
    out = []
    for path in sorted(set(sides[0]) | set(sides[1])):
        w, g = sides[0].get(path, Counter()), sides[1].get(path, Counter())
        if w == g:
            continue
        classes_w, classes_g = (sorted(c for c, _ in side.elements()) for side in (w, g))
        if not g:
            out.append(f"{missing}: {path} [{', '.join(classes_w)}]")
        elif not w:
            out.append(f"{extra}: {path} [{', '.join(classes_g)}]")
        elif classes_w != classes_g:
            out.append(f"different: {path} is [{', '.join(classes_g)}], expected [{', '.join(classes_w)}]")
        else:
            out.append(f"different source: {path} [{', '.join(classes_g)}]")
    return out


def same(a: Any, b: Any, tol: float = 1e-4) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isclose(a, b, rel_tol=1e-4, abs_tol=tol)  # the engine stores 32-bit floats
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(same(x, y, tol) for x, y in zip(a, b))
    return a == b


def diff_props(want: dict[str, dict[str, Any]], got: dict[str, dict[str, Any]]) -> list[str]:
    out = []
    for path, values in sorted(want.items()):
        for name, value in values.items():
            value = clean(value) if isinstance(value, str) else value
            actual = got.get(path, {}).get(name, "<not read>")
            # Part.Color is stored as three bytes
            if not same(value, actual, 1 / 255 if "Color" in name else 1e-4):
                out.append(f"different: {path}.{name} is {actual}, expected {value}")
    return out


# --- Roblox: reads -------------------------------------------------------------------------------


def get(url: str, key: str | None = None, **params: Any) -> requests.Response:
    """GET with a few retries. Errors never carry the URL: a download location is a signed link."""
    headers = luau_exec._headers(key) if key else {"User-Agent": roblox_web.API_USER_AGENT}
    problem = ""
    for wait in (2, 10, 30, 0):
        try:
            resp = requests.get(url, headers=headers, params=params or None, timeout=300)
            if resp.ok:
                return resp
            problem = f"HTTP {resp.status_code} {resp.text[:200]}"
            if resp.status_code != 429 and resp.status_code < 500:
                break
        except requests.RequestException as exc:
            problem = type(exc).__name__
        time.sleep(wait)
    raise PublishError(f"read from {url.split('/')[2]} failed: {problem}")


def all_versions(key: str) -> list[tuple[int, bool]]:
    """(number, published) of the place's 50 newest versions, newest first."""
    rows = get(f"{API}/assets/v1/assets/{PLACE}/versions", key, maxPageSize=50).json().get("assetVersions") or []
    return sorted(((int(r["path"].rsplit("/", 1)[1]), bool(r.get("published"))) for r in rows), reverse=True)


def published_versions(key: str) -> list[int]:
    """Published version numbers, newest first (among the place's 50 newest versions)."""
    found = [number for number, published in all_versions(key) if published]
    if not found:
        raise PublishError("Roblox lists no published version among the newest 50")
    return found


def download(key: str, version: int) -> bytes:
    meta = get(f"{API}/asset-delivery-api/v1/assetId/{PLACE}/version/{version}", key).json()
    if not meta.get("location"):
        raise PublishError(f"no download location for version {version}")
    data = get(meta["location"]).content
    size = next((int(m["value"]) for m in meta.get("assetMetadatas") or [] if m.get("metadataType") == 1), None)
    if not data.startswith(b"<roblox!") or (size is not None and len(data) != size):
        raise PublishError(f"version {version} did not download as a whole binary place file "
                           f"({len(data)} bytes, {size} advertised)")
    return data


def read_version(key: str, version: int, wanted: dict[str, Iterable[str]]) -> tuple[list[Item], dict[str, Any]]:
    """(every instance, the WANTED properties) of a place version, read by a Luau task inside it."""
    names = {path: list(props) for path, props in wanted.items()}
    script = READ_PLACE.replace("@REQUEST@", json.dumps({"services": SERVICES, "props": names}))
    for attempt in range(4):
        try:
            res = luau_exec.run_script(key, str(UNIVERSE), str(PLACE), script, "120s", label=f"read v{version}",
                                       version=version)
            break
        except SystemExit as exc:  # luau_exec's way of failing
            if "HTTP 429" not in str(exc) or attempt == 3:
                raise PublishError(f"reading version {version}: {exc}") from exc
            say("  Luau execution allows 5 tasks a minute; waiting 60 s")
            time.sleep(60)
        except requests.RequestException as exc:
            raise PublishError(f"reading version {version}: {type(exc).__name__}") from exc
    if res["state"] != "COMPLETE":
        raise PublishError(f"reading version {version} ended {res['state']}: {json.dumps(res['error'])[:300]}")
    data = json.loads(res["results"][0])
    if data["version"] != version:
        raise PublishError(f"asked to read version {version}, Roblox ran version {data['version']}")
    items = [tuple(line.split("\t")) for line in data["items"]]
    props = {path: dict(zip(names[path], values)) for path, values in dict(data["props"] or {}).items()}
    return items, props  # type: ignore[return-value]


def servers(key: str) -> tuple[list[dict[str, Any]], int]:
    """(running servers with their placeVersion, public server count). Studio Team Create is left out."""
    url, rows, token = f"{API}/game-runtime/v1/universes/{UNIVERSE}/places/{PLACE}/game-servers", [], None
    while True:
        page = get(url, key, **({"pageToken": token} if token else {})).json()
        rows += page.get("gameServers") or []
        token = page.get("nextPageToken")
        if not token:
            break
    public, cursor = 0, None
    while True:
        page = get(f"https://games.roblox.com/v1/games/{PLACE}/servers/Public", limit=100,
                   **({"cursor": cursor} if cursor else {})).json()
        public += len(page.get("data") or [])
        cursor = page.get("nextPageCursor")
        if not cursor:
            return [r for r in rows if "TEAM_CREATE" not in str(r.get("serverType")).upper()], public


def older_than(rows: list[dict[str, Any]], live: int) -> list[dict[str, Any]]:
    """The servers on a version older than LIVE; one without a version counts as old."""
    return [r for r in rows if (r.get("placeVersion") or 0) < live]


def print_servers(key: str) -> list[dict[str, Any]]:
    rows, public = servers(key)
    versions = Counter(r.get("placeVersion") for r in rows)
    say(f"  servers    {len(rows)} running" + "".join(f", {n} on v{v}" for v, n in versions.items())
        + f"; the public list shows {public} (it may lag)")
    return rows


def code_problems(want: tuple[list[str], list[Item], dict[str, Any]], items: list[Item],
                  props: dict[str, Any]) -> list[str]:
    roots, expect, expect_props = want
    return (diff_items(expect, [i for i in items if under(i[0], roots)], "missing", "extra")
            + diff_props(expect_props, props))


def wanted_props(want: tuple[list[str], list[Item], dict[str, Any]]) -> dict[str, list[str]]:
    wanted = {path: list(values) for path, values in want[2].items()}
    for service, names in SERVICE_PROPS.items():
        wanted[service] = list(dict.fromkeys(wanted.get(service, []) + names.split()))
    return wanted


def show(title: str, lines: list[str]) -> None:
    say(f"  {title}: {len(lines) or 'none'}")
    for line in lines:
        say(f"    {line}")


# --- Roblox: writes ------------------------------------------------------------------------------


def retryable(status: int | None, body: str) -> bool:
    """Busy, throttled, server-side or dropped (status None); no other 4xx."""
    return status is None or status == 429 or status >= 500 or "busy" in body.lower()


def upload(key: str, data: bytes, before: int, kind: str = "Published") -> int:
    """Upload DATA as a KIND ("Published" or "Saved") version and return its number. A try whose outcome is
    unknown is looked up among the versions after BEFORE first, so it is never sent twice blindly."""
    url = f"{API}/universes/v1/{UNIVERSE}/places/{PLACE}/versions"
    headers = luau_exec._headers(key) | {"Content-Type": "application/octet-stream"}
    for attempt, wait in enumerate((*RETRY_DELAYS, None), 1):
        status: int | None = None
        try:
            resp = requests.post(url, params={"versionType": kind}, data=data, headers=headers, timeout=600)
            status, body = resp.status_code, resp.text
            if resp.ok:
                try:
                    return int(resp.json()["versionNumber"])
                except (ValueError, KeyError, TypeError):
                    status = None  # accepted, but without a version number: look it up
        except requests.RequestException as exc:
            body = type(exc).__name__
        problem = f"try {attempt} failed: {'no usable answer' if status is None else f'HTTP {status}'} {body[:200]}"
        if not retryable(status, body):
            raise PublishError(f"upload {problem}")
        say(f"  upload     {problem}; checking again in {wait or 30} s")
        time.sleep(wait or 30)
        numbers = published_versions(key) if kind == "Published" else [number for number, _ in all_versions(key)]
        newer = [number for number in numbers if number > before]
        for number in newer:
            if download(key, number) == data:
                say(f"  upload     that try did land, as version {number}")
                return number
        if newer and kind == "Published":
            raise PublishError(f"version {newer[0]} was published meanwhile and is not this build")
    raise PublishError(f"upload gave up after {len(RETRY_DELAYS) + 1} tries")


def restart_old_servers(key: str) -> None:
    """Close servers on versions older than the published one and wait until none is left."""
    live = published_versions(key)[0]
    print_servers(key)
    try:
        resp = requests.post(f"{API}/cloud/v2/universes/{UNIVERSE}:restartServers", headers=luau_exec._headers(key),
                             json={"placeIds": [PLACE], "closeAllVersions": False, "bleedOffServers": False},
                             timeout=60)
    except requests.RequestException as exc:
        raise PublishError(f"restart request: {type(exc).__name__}") from exc
    if not resp.ok:
        raise PublishError(f"restart request: HTTP {resp.status_code} {resp.text[:300]}")
    say(f"  restart    accepted for servers older than v{live}")
    deadline = time.monotonic() + RESTART_WAIT
    while True:
        rows = print_servers(key)
        old = older_than(rows, live)
        if not old:
            return
        if time.monotonic() > deadline:
            raise PublishError(f"{len(old)} server(s) still on an older version after {RESTART_WAIT} s")
        time.sleep(15)


# --- commands ------------------------------------------------------------------------------------


def check_live(key: str) -> int:
    head = git("rev-parse", "HEAD").decode().strip()
    live = published_versions(key)[0]
    say(f"  live       version {live} of place {PLACE}")
    want = expected()
    problems = code_problems(want, *read_version(key, live, wanted_props(want)))
    show(f"live v{live} against HEAD {head[:12]}, differences", problems)
    try:
        old = len(older_than(print_servers(key), live))
        trouble = f"{old} server(s) still run a version older than v{live}" if old else ""
    except Exception as exc:  # whatever the reason, servers that cannot be listed are not known to be new
        trouble = f"the running servers could not be listed ({reason(exc)})"
    say(f"check-live: the live code {'DIFFERS from' if problems else 'equals'} HEAD {head[:12]}"
        + (f", but {trouble}" if trouble and not problems else f"; {trouble}" if trouble else ""))
    if problems:
        return CODE_DIFFERS
    if trouble:
        say(f"To finish the publish: {RESTART_COMMAND}")
        return OLD_SERVERS
    return 0


def scope_refusals(key: str) -> list[str]:
    resp = requests.post(f"{API}/api-keys/v1/introspect", json={"apiKey": key}, timeout=30)
    if not resp.ok:
        return [f"cannot read the key's scopes: HTTP {resp.status_code}"]
    info = resp.json()
    held = {(s.get("name"), op) for s in info.get("scopes") or [] for op in s.get("operations") or []
            if {"*", str(UNIVERSE)} & {str(u) for u in s.get("universeIds") or []}}
    out = [] if info.get("enabled", True) and not info.get("expired") else ["the API key is disabled or expired"]
    return out + [f"the API key lacks {name}:write for universe {UNIVERSE}"
                  for name in ("universe-places", "universe") if (name, "write") not in held]


def patched_build(data: bytes, want: tuple[list[str], list[Item], dict[str, Any]], texts: dict[str, bytes],
                  changed: list[str]) -> bytes:
    """DATA, a place file, with the source of each script in CHANGED replaced by HEAD's."""
    def text_path(script: rbx_binary.Script) -> str:
        return "/".join(clean(name) for name in script.path)

    paths = {text_path(s): s.path for s in rbx_binary.scripts(data)}
    if lost := [path for path in changed if path not in paths or path not in texts]:
        raise PublishError(f"not found as a script in the place file: {', '.join(lost)}")
    out = rbx_binary.replace_sources(data, {paths[path]: texts[path] for path in changed})
    held = [(text_path(s), s.cls, source_hash(s.source)) for s in rbx_binary.scripts(out)]
    if wrong := diff_items([i for i in want[1] if i[1] in SCRIPT_CLASSES], [i for i in held if under(i[0], want[0])],
                           "missing", "extra"):
        raise PublishError("the patched file does not hold HEAD's scripts: " + "; ".join(wrong))
    return out


def tool_made(live_data: bytes, data: bytes) -> bool:
    """Did --build-from-live make DATA, for this or an older HEAD? True when putting DATA's script sources
    into the live file gives DATA byte for byte. A version saved by Studio fails that even if only a script
    was edited: Roblox compresses the rewritten chunks differently."""
    try:
        old = {s.path: s.source for s in rbx_binary.scripts(live_data)}
        new = {s.path: s.source for s in rbx_binary.scripts(data) if old.get(s.path) != s.source}
        return rbx_binary.replace_sources(live_data, new) == data
    except Exception:  # not a file this tool could have made
        return False


def build_from_live(key: str, args: argparse.Namespace) -> int:
    head = git("rev-parse", "HEAD").decode().strip()
    listed = all_versions(key)
    live = published_versions(key)[0]
    say(f"publish_place: {'SAVE' if args.save else 'dry run of'} a build from live v{live}, HEAD {head[:12]}")
    refusals = scope_refusals(key)
    dirty = uncommitted()
    show("files under the synced paths that differ from HEAD", dirty)
    if dirty:
        refusals.append(f"{len(dirty)} file(s) under the synced paths are not committed")
    data = download(key, live)
    own: dict[int, bytes] = {}  # versions newer than live that this tool saved
    for number in (n for n, _ in listed if n > live):
        saved = download(key, number)
        if tool_made(data, saved):
            own[number] = saved
        else:
            refusals.append(f"version {number} is newer than live v{live} and this tool did not make it: it holds "
                            "unshipped Studio work that this build would pass over")
    show("newer unpublished versions made by this tool", [f"version {number}" for number in own])
    texts: dict[str, bytes] = {}
    want = expected(texts)
    problems = code_problems(want, *read_version(key, live, wanted_props(want)))
    prefix = "different source: "
    changed = [p.removeprefix(prefix).rsplit(" [", 1)[0] for p in problems if p.startswith(prefix)]
    structural = [p for p in problems if not p.startswith(prefix)]
    show("scripts whose source would change", changed)
    show("differences this route cannot make", structural)
    if structural:
        refusals.append(f"{len(structural)} difference(s) are not script source. Use the Studio route: Rojo sync, "
                        "then save_place (AGENTS.md > Publishing)")
    for r in refusals:
        say(f"  {'REFUSED' if args.save else 'would refuse'}: {r}")
    if refusals:
        say(f"Nothing saved. Live is still v{live}.")
        return 1
    if not changed:
        say(f"Nothing to build: live v{live} already holds HEAD's code. Nothing saved.")
        return 0
    build = patched_build(data, want, texts, changed)
    digest = hashlib.sha256(build).hexdigest()
    say(f"  build      {len(build):,} bytes (live {len(data):,}), sha256 {digest[:16]}; read back, only "
        f"{len(changed)} source(s) differ from v{live}")
    if same_build := [number for number, saved in own.items() if saved == build]:
        say(f"Already saved: version {same_build[0]} is this build. Nothing saved now. Live is still v{live}.\n"
            f"Next: python tools/publish_place.py --source-version {same_build[0]}")
        return 0
    if not args.save:
        say(f"dry run: the build passes every check, nothing saved. Live is still v{live}.")
        return 0

    if git("rev-parse", "HEAD").decode().strip() != head or all_versions(key) != listed:
        raise PublishError(f"HEAD or the place's versions changed during the checks; nothing saved, was v{live}")
    try:
        new = upload(key, build, listed[0][0], "Saved")
    except Exception as exc:
        raise PublishError(f"{reason(exc)}\nNOT CONFIRMED SAVED. This run publishes nothing; "
                           f"v{live} was live.") from exc
    say(f"  saved      version {new}")
    try:
        if (back := hashlib.sha256(download(key, new)).hexdigest()) != digest:
            raise PublishError(f"it reads back as sha256 {back[:16]}, not {digest[:16]}")
        if (now := published_versions(key)[0]) != live:
            raise PublishError(f"the live version is now v{now}, it was v{live}")
    except Exception as exc:
        raise PublishError(f"{reason(exc)}\nVersion {new} was saved but NOT VERIFIED; do not publish it "
                           "before you know why.") from exc
    say(f"done: version {new} is saved and reads back equal. The live version is unchanged, v{live}.\n"
        f"Next: python tools/publish_place.py --source-version {new}")
    return 0


def run(key: str, args: argparse.Namespace) -> int:
    version = args.source_version
    head = git("rev-parse", "HEAD").decode().strip()
    live = published_versions(key)[0]
    say(f"publish_place: {'PUBLISH' if args.publish else 'dry run'}, version {version} over live v{live}, "
        f"HEAD {head[:12]}")
    if args.owner_request:
        say(f"  owner      {args.owner_request}")
    refusals = scope_refusals(key)
    dirty = uncommitted()
    show("files under the synced paths that differ from HEAD", dirty)
    if dirty:
        refusals.append(f"{len(dirty)} file(s) under the synced paths are not committed")
    if version <= live:
        refusals.append(f"version {version} is not newer than the live version {live}")

    data = download(key, version)
    digest = hashlib.sha256(data).hexdigest()
    say(f"  build      version {version}, {len(data):,} bytes, sha256 {digest[:16]}")
    want = expected()
    wanted = wanted_props(want)
    items, props = read_version(key, version, wanted)
    problems = code_problems(want, items, props)
    show(f"Rojo-managed content, v{version} against HEAD", problems)
    if problems:
        refusals.append(f"version {version} does not hold HEAD's code ({len(problems)} differences)")

    live_items, live_props = (items, props) if version == live else read_version(key, live, wanted)
    outside = [[i for i in side if not under(i[0], want[0])] for side in (live_items, items)]
    services = {s: {n: v for n, v in live_props.get(s, {}).items() if n not in want[2].get(s, {})}
                for s in SERVICE_PROPS}
    place = diff_items(*outside, "removed", "added") + diff_props(services, props)
    show(f"other place content, v{version} against live v{live}", place)
    if place and args.accept_place_changes:
        say(f"  accepted   {args.accept_place_changes}")
    elif place:
        refusals.append(f"{len(place)} place change(s) outside Rojo; if they are meant to ship, "
                        "--accept-place-changes \"<why>\"")
    for r in refusals:
        say(f"  {'REFUSED' if args.publish else 'would refuse'}: {r}")
    if refusals:
        say(f"Nothing uploaded. Live is still v{live}.")
        return 1
    if not args.publish:
        say(f"dry run: passes every check, nothing uploaded. Live is still v{live}.")
        return 0

    if git("rev-parse", "HEAD").decode().strip() != head or published_versions(key)[0] != live:
        raise PublishError(f"HEAD or the live version changed during the checks; nothing uploaded, was v{live}")
    say(f"  rollback   the previous version is {live}")
    try:
        new = upload(key, data, live)
    except Exception as exc:
        raise PublishError(f"{reason(exc)}\nNOT CONFIRMED LIVE. Before this run v{live} was live; no server was "
                           "restarted. Run --check-live before trying again: it says what is left to do.") from exc
    state = f"Version {new} was accepted as published (previous: {live})"
    try:
        for _ in range(8):
            if (newest := published_versions(key)[0]) >= new:
                break
            time.sleep(15)
        if newest != new:
            raise PublishError(f"Roblox lists v{newest} as the published version, not v{new}")
        if (back := hashlib.sha256(download(key, new)).hexdigest()) != digest:
            raise PublishError(f"v{new} reads back as sha256 {back[:16]}, not {digest[:16]}")
        say(f"  live       version {new}, read back, sha256 {digest[:16]} matches")
        problems = code_problems(want, *read_version(key, new, wanted))
        show(f"live v{new} against HEAD {head[:12]}, differences", problems)
        if problems:
            raise PublishError(f"live v{new} does not hold HEAD's code")
    except Exception as exc:
        raise PublishError(f"{reason(exc)}\n{state}, but NOT VERIFIED. No server was restarted, so running "
                           "servers keep the old code. Run --check-live: it says what is left to do.") from exc
    try:
        restart_old_servers(key)
    except Exception as exc:
        raise PublishError(f"{reason(exc)}\n{state} and verified: new servers run it. Old servers are NOT "
                           f"confirmed closed. Finish with: {RESTART_COMMAND}") from exc
    say(f"done: v{new} is live with HEAD {head[:12]}, no server runs an older version. Previous version: {live}.")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check-live", action="store_true", help="Read only: does the live code equal HEAD?")
    mode.add_argument("--source-version", type=int, metavar="N", help="Saved place version to check or publish.")
    mode.add_argument("--build-from-live", action="store_true",
                      help="Make a version from the live one with HEAD's script sources (default: dry run).")
    mode.add_argument("--restart-servers", action="store_true",
                      help="Only close servers older than the published version (needs --confirm).")
    ap.add_argument("--save", action="store_true",
                    help="With --build-from-live: save it as a new version, not published.")
    ap.add_argument("--publish", action="store_true", help="Upload version N to players (default: dry run).")
    ap.add_argument("--confirm", help=f"The place id, {PLACE}.")
    ap.add_argument("--owner-request", help="The owner's words asking for this publish.")
    ap.add_argument("--accept-place-changes", metavar="WHY", help="Ship differences outside the Rojo folders.")
    args = ap.parse_args(argv)
    if args.publish and not args.source_version:
        ap.error("--publish needs --source-version N")
    if args.save and not args.build_from_live:
        ap.error("--save needs --build-from-live")
    if (args.publish or args.restart_servers or args.save) and args.confirm != str(PLACE):
        ap.error(f"this writes to the real place: pass --confirm {PLACE}")
    if args.publish and not (args.owner_request or "").strip():
        ap.error("--publish needs --owner-request with the owner's words")
    try:
        key = luau_exec.load_api_key()
        if args.check_live:
            return check_live(key)
        if args.restart_servers:
            restart_old_servers(key)
            return 0
        return build_from_live(key, args) if args.build_from_live else run(key, args)
    except (PublishError, rbx_binary.RbxError, requests.RequestException) as exc:
        say(f"FAILED: {reason(exc)}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
