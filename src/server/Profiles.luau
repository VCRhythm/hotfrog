-- ServerScriptService/Server/Profiles (ModuleScript)
-- The single per-player profile: one DataStore, one cache, one schema shared by
-- every server system (skins, Fly currency, gifts, high score). This is the
-- "consolidate all per-player state behind one profile" the docs call for
-- (see ../../docs/roblox-port/08-frog-skins-and-store.md and 09-gifts-and-ads.md).
--
-- Other server scripts: require this, read/write `Profiles.get(player)`, call
-- `Profiles.save(player)` after meaningful changes, and react to `Profiles.Loaded`.
--
-- Hardening notes (see docs/roblox-port/07-multiplayer.md, 09-gifts-and-ads.md):
--   * Saves merge onto whatever is currently stored (via UpdateAsync) instead of
--     blindly overwriting it, so a slow/late write can never lower highScore,
--     drop an owned skin, or lose a processed purchase receipt.
--   * A small session lock (owner = this server's JobId, stamped with os.time())
--     rides along in the same record so a player rejoining a new server before
--     the old one's save lands doesn't load stale data out from under it. A rejoin
--     to the same server starts from the previous visit's in-memory state.
--   * DataStore calls are retried with exponential backoff; a profile that never
--     manages to load is marked non-saveable (Profiles.loadFailed) so it can't
--     later stomp the player's real data with a fresh default.
--   * In Studio with API access to DataStores disabled, the module degrades to
--     in-memory-only profiles after a single warn instead of erroring on every call.

local Players = game:GetService("Players")
local DataStoreService = game:GetService("DataStoreService")
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local RunService = game:GetService("RunService")
local HttpService = game:GetService("HttpService")

local Catalog = require(ReplicatedStorage.Shared.SkinCatalog)
local SkinTints = require(ReplicatedStorage.Shared.SkinTints)

export type Profile = {
	highScore: number,
	flys: number,
	owned: { [number]: boolean },
	selected: number,
	applied: { [string]: number | boolean }, -- receipt id -> Flys granted (true: older record)
	giftSeed: number,
	lastGift: number,
	musicOn: boolean, -- Unity VariableManager.IsPlayingMusic
	tutorialDone: boolean,
	bugsCaught: number, -- lifetime stat; Unity VariableManager.BugsCaught
	streak: number, -- daily login streak length (DailyService; not in Unity)
	streakDay: number, -- UTC day index (os.time() // 86400) of the last daily claim, 0 = never
	missionDay: number, -- UTC day index the `missions` progress belongs to (MissionService; not in Unity)
	missions: { [string]: number }, -- daily mission id -> progress, clamped to its target
	jarFlys: number, -- lifetime Flys fed into the Fly Jar (SkinService FeedJar; JarTiers titles; not in Unity)
	ownedTints: { [string]: boolean }, -- SkinTints.key(skinId, tintId) -> owned (SkinService BuyTint; not in Unity)
	selectedTints: { [string]: number }, -- tostring(skinId) -> tint id worn on that skin, 0 = none
}

-- What actually lives at the DataStore key: the profile plus the session lock.
-- (Older saves from before this record wrapper existed are a bare Profile-shaped
-- table at the top level; `unwrap` below handles both.)
-- `visit` numbers this server's loads: a same-server rejoin shares `owner`, so it
-- is what tells one visit's lock from another's. Older servers neither write nor read it.
type StoredLock = { owner: string, at: number, visit: number? }
type Visit = {
	id: number,
	stamped: boolean,
	released: boolean,
	superseded: boolean, -- a later visit's load took over: write nothing more
	saved: boolean, -- the final save landed
	pending: number, -- saves in flight
}
type StoredRecord = { profile: any, lock: StoredLock? }

local store = DataStoreService:GetDataStore("HotfrogProfiles_v1")
local orderedBest = DataStoreService:GetOrderedDataStore("HotfrogGlobalBest_v1")
-- Daily/weekly boards: one OrderedDataStore per period, keyed by period index
-- (see periodKeys below), fetched lazily so old periods are never touched again.
local periodStores: { [string]: OrderedDataStore } = {}
-- Best score already written to the current day/week board this session, per
-- player, so a run only costs an OrderedDataStore write when it beats it.
type PeriodBest = { day: number, dayBest: number, week: number, weekBest: number }
local periodBest: { [Player]: PeriodBest } = {}
local cache: { [Player]: Profile } = {}
local loadFailed: { [Player]: boolean } = {}
local loadedEvent = Instance.new("BindableEvent")
local visits: { [Player]: Visit } = {} -- set alongside cache
local lastVisitId = 0
-- The newest loaded visit's live profile (by UserId), until its final save has
-- landed and no save is pending: a rejoin to this server starts from it. Set at
-- load, so it is there even if PlayerRemoving runs after the next load.
local latest: { [number]: { profile: Profile, visit: Visit } } = {}

local Profiles = {}
Profiles.Loaded = loadedEvent.Event -- fires (player, profile) once a profile is ready

-- Identifies this server for the session lock. game.JobId is "" in Studio, so
-- fall back to a per-run GUID (only meaningful if the Studio probe below finds
-- API access actually enabled).
local STUDIO_OWNER_PREFIX = "studio-"
local SESSION_ID = if game.JobId ~= "" then game.JobId else STUDIO_OWNER_PREFIX .. HttpService:GenerateGUID(false)

local AUTOSAVE_INTERVAL = 120 -- seconds between periodic full-profile autosaves
local SAVE_ATTEMPTS, SAVE_RETRY_BASE = 3, 1 -- ~1s, 2s backoff (bounded ~3s worst case)
local LOAD_ATTEMPTS, LOAD_RETRY_BASE = 5, 1 -- ~1s,2s,4s,8s backoff (bounded ~15s worst case)
local LOCK_STALE_SECONDS = 300 -- a lock this old is an abandoned/crashed session -- steal it
local SHUTDOWN_BUDGET = 25 -- seconds; BindToClose gets ~30s from Roblox, leave headroom
local UPDATE_REQUEST_TYPE = Enum.DataStoreRequestType.UpdateAsync

-- Set once at startup: true only when we're in Studio and a DataStore call
-- actually failed, i.e. "Studio Access to API Services" is off. Live servers
-- never set this -- a real outage there goes through the retry/warn path instead.
local apiAccessDisabled = false

local function keyFor(player: Player): string
	return "u_" .. player.UserId
end

local function defaultProfile(): Profile
	local owned: { [number]: boolean } = {}
	for id, entry in pairs(Catalog) do
		if entry.default then
			owned[id] = true
		end
	end
	return {
		highScore = 0,
		flys = 0,
		owned = owned,
		selected = 1,
		applied = {},
		giftSeed = 0,
		lastGift = 0,
		musicOn = true,
		tutorialDone = false,
		bugsCaught = 0,
		streak = 0,
		streakDay = 0,
		missionDay = 0,
		missions = {},
		jarFlys = 0,
		ownedTints = {},
		selectedTints = {},
	}
end

-- Always (re)grant default skins, in case the roster gained new free ones since
-- this profile was last saved.
local function grantDefaultSkins(p: Profile)
	for id, entry in pairs(Catalog) do
		if entry.default then
			p.owned[id] = true
		end
	end
end

-- Blue Frog (skin id 2) became Hot Frog's "Blue" colourway (SkinTints id 5;
-- b-20261012-212255-idh7). Owners of the old skin get the tint, a worn Blue Frog
-- becomes Hot Frog wearing Blue, and id 2 is removed so it is never owned or
-- selected. Idempotent; runs on every raw-data -> profile path, before any use.
local OLD_BLUE_FROG = 2
local BLUE_TINT_ID = 5
local function migrateBlueFrog(p: Profile)
	if p.owned[OLD_BLUE_FROG] then
		p.ownedTints[SkinTints.key(1, BLUE_TINT_ID)] = true
		p.owned[OLD_BLUE_FROG] = nil
	end
	if p.selected == OLD_BLUE_FROG then
		p.selected = 1
		p.selectedTints["1"] = BLUE_TINT_ID
		p.ownedTints[SkinTints.key(1, BLUE_TINT_ID)] = true
	end
	p.selectedTints[tostring(OLD_BLUE_FROG)] = nil
	if not Catalog[p.selected] or Catalog[p.selected].hidden then
		p.selected = 1
	end
end

-- Merge a loaded DataStore table onto a fresh default (forward-compatible; numeric
-- keys come back from JSON as strings, so coerce them).
local function reconcile(p: Profile, data: any)
	if type(data) ~= "table" then
		return
	end
	p.highScore = tonumber(data.highScore) or p.highScore
	p.flys = tonumber(data.flys) or p.flys
	p.selected = tonumber(data.selected) or p.selected
	p.giftSeed = tonumber(data.giftSeed) or p.giftSeed
	p.lastGift = tonumber(data.lastGift) or p.lastGift
	p.bugsCaught = tonumber(data.bugsCaught) or p.bugsCaught
	p.streak = tonumber(data.streak) or p.streak
	p.streakDay = tonumber(data.streakDay) or p.streakDay
	p.missionDay = tonumber(data.missionDay) or p.missionDay
	p.jarFlys = tonumber(data.jarFlys) or p.jarFlys
	if type(data.missions) == "table" then
		for k, v in pairs(data.missions) do
			p.missions[tostring(k)] = tonumber(v) or 0
		end
	end
	if type(data.musicOn) == "boolean" then
		p.musicOn = data.musicOn
	end
	if type(data.tutorialDone) == "boolean" then
		p.tutorialDone = data.tutorialDone
	end
	if type(data.owned) == "table" then
		for k, v in pairs(data.owned) do
			local id = tonumber(k)
			if id and v then
				p.owned[id] = true
			end
		end
	end
	if type(data.applied) == "table" then
		for k, v in pairs(data.applied) do
			if v then
				p.applied[tostring(k)] = if type(v) == "number" then v else true
			end
		end
	end
	if type(data.ownedTints) == "table" then
		for k, v in pairs(data.ownedTints) do
			if v then
				p.ownedTints[tostring(k)] = true
			end
		end
	end
	if type(data.selectedTints) == "table" then
		for k, v in pairs(data.selectedTints) do
			local tint = tonumber(v)
			if tint then
				p.selectedTints[tostring(k)] = tint
			end
		end
	end
	migrateBlueFrog(p)
end

-- Pull the Profile-shaped table out of a raw DataStore value, whether it's the
-- new { profile, lock } envelope or an old bare-profile save.
local function unwrapProfile(data: any): any
	if type(data) == "table" then
		if type(data.profile) == "table" then
			return data.profile
		end
		-- A first-time player's stamp has no profile yet: never nest the envelope.
		if data.lock ~= nil then
			return nil
		end
	end
	return data
end

local function unwrapLock(data: any): StoredLock?
	if type(data) == "table" and type(data.lock) == "table" then
		return data.lock
	end
	return nil
end

local function ownsLock(lock: StoredLock, visit: Visit): boolean
	return lock.owner == SESSION_ID and lock.visit == visit.id
end

-- Runs `fn` up to `attempts` times with exponential backoff (base, base*2, ...),
-- warning with `context` on final failure. Mirrors pcall's (ok, result) shape.
local function withRetry(fn: () -> any, attempts: number, base: number, context: string): (boolean, any)
	local lastResult: any = nil
	for i = 1, attempts do
		local ok, result = pcall(fn)
		if ok then
			return true, result
		end
		lastResult = result
		if i < attempts then
			task.wait(base * (2 ^ (i - 1)))
		end
	end
	warn(("[Profiles] %s failed after %d attempt(s): %s"):format(context, attempts, tostring(lastResult)))
	return false, lastResult
end

-- One-time Studio probe: if DataStore API access is off, every real call would
-- otherwise error the same way forever. Detect it once and degrade quietly.
local function probeStudioAccess()
	if not RunService:IsStudio() then
		return
	end
	local ok, err = pcall(function()
		store:GetAsync("__hotfrog_probe__")
	end)
	if not ok then
		apiAccessDisabled = true
		warn(
			"[Profiles] Studio API access to DataStores is unavailable ('"
				.. tostring(err)
				.. "'); using in-memory, non-persisted profiles for this session. "
				.. 'Enable "Studio Access to API Services" in Game Settings to test persistence locally.'
		)
	end
end
-- Requiring this module must not yield: server scripts create their remotes after
-- requiring it, and a slow first GetAsync left clients stuck in WaitForChild. So
-- the probe runs on its own thread and load() waits for it instead.
local studioProbed = false
task.spawn(function()
	probeStudioAccess()
	studioProbed = true
end)

-- Build the record to write for `p`, merging onto whatever `old` (the value
-- UpdateAsync just handed us) already holds so a stale/slow writer can never
-- lower highScore, bugsCaught or jarFlys, drop an owned skin or tint, or un-apply a receipt.
local function mergeForSave(old: any, p: Profile, visit: Visit): StoredRecord
	local merged: Profile = {
		highScore = p.highScore,
		flys = p.flys,
		owned = {},
		selected = p.selected,
		applied = {},
		giftSeed = p.giftSeed,
		lastGift = p.lastGift,
		musicOn = p.musicOn,
		tutorialDone = p.tutorialDone,
		bugsCaught = p.bugsCaught,
		streak = p.streak,
		streakDay = p.streakDay,
		missionDay = p.missionDay,
		missions = table.clone(p.missions),
		jarFlys = p.jarFlys,
		ownedTints = {},
		selectedTints = table.clone(p.selectedTints),
	}
	for key in pairs(p.ownedTints) do
		merged.ownedTints[key] = true
	end
	for id in pairs(p.owned) do
		merged.owned[id] = true
	end
	for id, v in pairs(p.applied) do
		merged.applied[id] = v
	end

	local oldProfile = unwrapProfile(old)
	if type(oldProfile) == "table" then
		local oldHighScore = tonumber(oldProfile.highScore)
		if oldHighScore and oldHighScore > merged.highScore then
			merged.highScore = oldHighScore
		end
		local oldBugs = tonumber(oldProfile.bugsCaught)
		if oldBugs and oldBugs > merged.bugsCaught then
			merged.bugsCaught = oldBugs
		end
		-- The jar only ever fills, so a stale writer can't empty it.
		local oldJar = tonumber(oldProfile.jarFlys)
		if oldJar and oldJar > merged.jarFlys then
			merged.jarFlys = oldJar
		end
		-- A stale writer must not roll the daily streak back (that would let the
		-- same UTC day be claimed twice): keep whichever claim day is newer.
		local oldStreakDay = tonumber(oldProfile.streakDay)
		if oldStreakDay and oldStreakDay > merged.streakDay then
			merged.streakDay = oldStreakDay
			merged.streak = tonumber(oldProfile.streak) or merged.streak
		end
		-- Same for daily missions: a newer day wins outright, the same day keeps
		-- the higher progress per mission, so a reward can't be earned twice.
		local oldMissionDay = tonumber(oldProfile.missionDay) or 0
		local oldMissions = if type(oldProfile.missions) == "table" then oldProfile.missions else {}
		if oldMissionDay > merged.missionDay then
			merged.missionDay = oldMissionDay
			merged.missions = {}
		end
		if oldMissionDay == merged.missionDay then
			for k, v in pairs(oldMissions) do
				local n = tonumber(v)
				if n and n > (merged.missions[tostring(k)] or 0) then
					merged.missions[tostring(k)] = n
				end
			end
		end
		if type(oldProfile.owned) == "table" then
			for k, v in pairs(oldProfile.owned) do
				local id = tonumber(k)
				if id and v then
					merged.owned[id] = true
				end
			end
		end
		-- a stale record may still hold the retired Blue Frog: carry it as the tint
		migrateBlueFrog(merged)
		if type(oldProfile.applied) == "table" then
			-- A grant the store holds and this copy never had is added to its
			-- balance, and the copy adopts it, so flys and applied stay a pair.
			local missing, unknown = 0, false
			for k, v in pairs(oldProfile.applied) do
				if v then
					local id = tostring(k)
					if not p.applied[id] then
						p.applied[id] = v
						if type(v) == "number" then
							missing += v
						else
							unknown = true
						end
					end
					if type(merged.applied[id]) ~= "number" then
						merged.applied[id] = v
					end
				end
			end
			if unknown then
				-- No amount recorded: only the stored balance holds that grant. If
				-- this copy also has one the store lacks, add both (restoring a
				-- spend beats losing a purchase).
				local unstored = false
				for id in pairs(p.applied) do
					unstored = unstored or not oldProfile.applied[id]
				end
				merged.flys = (tonumber(oldProfile.flys) or 0) + (if unstored then p.flys else 0)
			else
				merged.flys += missing
			end
			p.flys = merged.flys
		end
		-- Bought tints are a union, like owned skins.
		if type(oldProfile.ownedTints) == "table" then
			for k, v in pairs(oldProfile.ownedTints) do
				if v then
					merged.ownedTints[tostring(k)] = true
				end
			end
		end
	end

	-- Release only this visit's lock. A running visit stamps its own, but never
	-- over a later visit's or another server's live one.
	local lock = unwrapLock(old)
	if visit.released then
		if lock and ownsLock(lock, visit) then
			lock = nil
		end
	elseif
		not lock
		or os.time() - lock.at >= LOCK_STALE_SECONDS
		or (lock.owner == SESSION_ID and (lock.visit or 0) <= visit.id)
	then
		lock = { owner = SESSION_ID, at = os.time(), visit = visit.id }
	end

	-- The DataStore keeps a numeric-key table only up to its first gap ({1, 10}
	-- comes back as {1}), so owned skins go in under string keys.
	local owned: { [string]: boolean } = {}
	for id in pairs(merged.owned) do
		owned[tostring(id)] = true
	end
	local record: any = merged
	record.owned = owned

	return { profile = record, lock = lock }
end

function Profiles.get(player: Player): Profile?
	return cache[player]
end

-- True once a profile failed to load after retries: gameplay proceeds on an
-- in-memory default, but that default is never persisted (see `doSave`), so it
-- can't overwrite the player's real save once the underlying issue clears up.
function Profiles.loadFailed(player: Player): boolean
	return loadFailed[player] == true
end

-- Drop `visit`'s lock when there is nothing of its own to save. Only removes it:
-- the stored profile is written back as read, never from memory.
local function releaseLock(key: string, visit: Visit)
	withRetry(function()
		store:UpdateAsync(key, function(old: any)
			local lock = unwrapLock(old)
			if not lock or not ownsLock(lock, visit) then
				return nil
			end
			return { profile = unwrapProfile(old) }
		end)
	end, SAVE_ATTEMPTS, SAVE_RETRY_BASE, "lock release for " .. key)
end

local function doSave(player: Player, release: boolean): boolean
	local p = cache[player]
	if not p or apiAccessDisabled then
		return false
	end
	local visit = visits[player]
	local userId = player.UserId
	local key = keyFor(player)
	if loadFailed[player] then
		-- A stamp can commit and still error, leaving a lock behind a failed load.
		if release and visit.stamped then
			releaseLock(key, visit)
		end
		return false
	end
	-- Sticky: a save still queued behind the final one must not lock the key again.
	visit.released = visit.released or release
	if release then
		visit.saved = false
	end
	visit.pending += 1
	local dropped = false
	local ok = withRetry(function()
		store:UpdateAsync(key, function(old: any)
			-- A later visit took over this one's state: writing it now could undo
			-- what that visit changed (e.g. give back spent Flys).
			local lock = unwrapLock(old)
			dropped = visit.superseded or (lock ~= nil and lock.owner == SESSION_ID and (lock.visit or 0) > visit.id)
			if dropped then
				return nil
			end
			return mergeForSave(old, p, visit)
		end)
	end, SAVE_ATTEMPTS, SAVE_RETRY_BASE, "save for " .. key)
	visit.pending -= 1
	if release and ok and not dropped then
		visit.saved = true
	end
	local kept = latest[userId]
	if kept and kept.visit == visit and visit.saved and visit.pending == 0 then
		latest[userId] = nil
	end
	-- A dropped save must not acknowledge a purchase.
	return ok and not dropped
end

-- Roblox throttles writes to one key to roughly one per 6 s; several services
-- call Profiles.save back to back (grab bots, Fly awards, high score, mission
-- progress), which queued requests ("DataStore request was added to queue").
-- So non-final saves are coalesced: at most one per SAVE_MIN_INTERVAL per
-- player, with a single trailing save so the latest in-memory state still
-- lands. PlayerRemoving/BindToClose call doSave directly and are not delayed.
local SAVE_MIN_INTERVAL = 7
local lastSaveAt: { [Player]: number } = {}
local saveScheduled: { [Player]: boolean } = {}

function Profiles.save(player: Player)
	if saveScheduled[player] then
		return -- the pending trailing save will read the latest state
	end
	local last = lastSaveAt[player]
	local wait = if last then SAVE_MIN_INTERVAL - (os.clock() - last) else 0
	if wait <= 0 then
		lastSaveAt[player] = os.clock()
		doSave(player, false)
		return
	end
	saveScheduled[player] = true
	task.delay(wait, function()
		saveScheduled[player] = nil
		if cache[player] then
			lastSaveAt[player] = os.clock()
			doSave(player, false)
		end
	end)
end

-- Immediate save for purchases (receipts, game passes, Fly spends): these must
-- be on disk before they're acknowledged, so they skip the coalescing. Returns
-- whether the write succeeded; with Studio API access off there is nothing to
-- write to, so that counts as success (as it did before saves were coalesced).
function Profiles.saveNow(player: Player): boolean
	if apiAccessDisabled then
		return true
	end
	lastSaveAt[player] = os.clock()
	return doSave(player, false)
end

-- Mirror a new personal best into the OrderedDataStore so a global top-N is
-- queryable (doc 07, Leaderboard & persistence). Call when highScore improves.
-- UpdateAsync + max() so a slow/late write can never lower the stored best.
function Profiles.recordGlobalBest(player: Player, best: number)
	if apiAccessDisabled then
		return
	end
	local key = keyFor(player)
	withRetry(function()
		orderedBest:UpdateAsync(key, function(old: any)
			local oldBest = tonumber(old)
			if oldBest and oldBest > best then
				return oldBest
			end
			return best
		end)
	end, SAVE_ATTEMPTS, SAVE_RETRY_BASE, "recordGlobalBest for " .. key)
end

-- Period indices for the daily/weekly boards, both UTC: day = days since the
-- Unix epoch; week = (day + 3) // 7, i.e. weeks run Monday 00:00 UTC to
-- Sunday 23:59 UTC (epoch day 0 was a Thursday, so +3 puts the boundary on
-- Monday). Not the ISO week number, just a monotonic Monday-aligned index.
function Profiles.periodKeys(): (number, number)
	local day = os.time() // 86400
	return day, (day + 3) // 7
end

local function periodStore(name: string): OrderedDataStore
	local s = periodStores[name]
	if not s then
		s = DataStoreService:GetOrderedDataStore(name)
		periodStores[name] = s
	end
	return s
end

local function dailyStore(day: number): OrderedDataStore
	return periodStore("HotfrogDailyBest_v1_d" .. day)
end

local function weeklyStore(week: number): OrderedDataStore
	return periodStore("HotfrogWeeklyBest_v1_w" .. week)
end

local function writeMax(ordered: OrderedDataStore, key: string, score: number, context: string)
	withRetry(function()
		ordered:UpdateAsync(key, function(old: any)
			local oldBest = tonumber(old)
			if oldBest and oldBest >= score then
				return nil -- cancel: nothing to raise, saves the write
			end
			return score
		end)
	end, SAVE_ATTEMPTS, SAVE_RETRY_BASE, context)
end

-- Record a finished run on the daily and weekly boards. Called for every run;
-- only writes the period(s) whose in-session best this score beats (UpdateAsync
-- + max covers a best set earlier on another server). Yields; spawn it.
function Profiles.recordPeriodScore(player: Player, score: number)
	if apiAccessDisabled or score <= 0 then
		return
	end
	local day, week = Profiles.periodKeys()
	local pb = periodBest[player]
	if not pb then
		pb = { day = day, dayBest = 0, week = week, weekBest = 0 }
		periodBest[player] = pb
	end
	if pb.day ~= day then
		pb.day, pb.dayBest = day, 0
	end
	if pb.week ~= week then
		pb.week, pb.weekBest = week, 0
	end
	local key = keyFor(player)
	if score > pb.dayBest then
		pb.dayBest = score
		writeMax(dailyStore(day), key, score, "recordPeriodScore (day) for " .. key)
	end
	if score > pb.weekBest then
		pb.weekBest = score
		writeMax(weeklyStore(week), key, score, "recordPeriodScore (week) for " .. key)
	end
end

export type TopEntry = { userId: number, score: number }
export type Period = "all" | "daily" | "weekly"

-- Global top-N for a world-leaderboard surface: all-time personal bests, or
-- the current UTC day's / week's best runs. Returns an empty list on
-- DataStore failure rather than erroring.
function Profiles.topScores(count: number, period: Period?): { TopEntry }
	local results: { TopEntry } = {}
	if apiAccessDisabled then
		return results
	end
	local ordered = orderedBest
	if period == "daily" or period == "weekly" then
		local day, week = Profiles.periodKeys()
		ordered = if period == "daily" then dailyStore(day) else weeklyStore(week)
	end
	local ok, pages = pcall(function()
		return ordered:GetSortedAsync(false, math.clamp(count, 1, 100))
	end)
	if not ok then
		return results
	end
	for _, entry in pages:GetCurrentPage() do
		local userId = tonumber(string.match(entry.key, "%d+"))
		if userId then
			table.insert(results, { userId = userId, score = tonumber(entry.value) or 0 })
		end
	end
	return results
end

-- PlayerRemoving has nothing to save or release for a player whose load() is
-- still yielding, so load() has to notice the departure itself.
local function hasLeft(player: Player): boolean
	return player.Parent ~= Players
end

local function load(player: Player)
	loadFailed[player] = nil
	player:SetAttribute("ProfileLoadFailed", false)

	while not studioProbed do
		task.wait()
	end
	if hasLeft(player) then
		return
	end
	lastVisitId += 1
	local visit: Visit = {
		id = lastVisitId,
		stamped = false,
		released = false,
		superseded = false,
		saved = false,
		pending = 0,
	}

	if apiAccessDisabled then
		local p = defaultProfile()
		grantDefaultSkins(p)
		visits[player] = visit
		cache[player] = p
		loadedEvent:Fire(player, p)
		return
	end

	local key = keyFor(player)
	local data: any = nil -- the stored value as last read
	local loaded: any = nil -- the profile this visit starts from
	local everSucceeded = false
	local lastErr: any = nil

	-- Fetch-and-check-lock loop: doubles as transient-error retry (a real
	-- outage just keeps failing every attempt) and as the "wait for the old
	-- session's release" retry (a healthy lock clears within a save or two).
	-- If the lock is still fresh after every attempt we proceed anyway rather
	-- than block the player from ever joining -- the merge-safe save below
	-- means that race can't drop highScore/owned/applied even in that case.
	--
	-- The read is an UpdateAsync so that, when the lock is free, we stamp OUR lock
	-- in the same atomic step -- a plain GetAsync would leave the record unlocked
	-- until the first save, which is exactly the window a quick rejoin lands in.
	-- Returning nil from the transform cancels the write (lock held elsewhere).
	for attempt = 1, LOAD_ATTEMPTS do
		if hasLeft(player) then
			break
		end
		local free = false
		local wrote = false
		local written: any = nil
		local forceSteal = attempt == LOAD_ATTEMPTS
		local ok, result = pcall(function()
			local seen: any = nil
			store:UpdateAsync(key, function(old: any)
				seen = old
				wrote = false
				if hasLeft(player) then
					return nil -- never stamp or steal for a player who is gone
				end
				local lock = unwrapLock(old)
				-- Every Studio Play session mints a fresh random SESSION_ID (game.JobId
				-- is "" in Studio), so back-to-back playtests always look like a foreign
				-- server to each other even though there's only ever one tester. A lock
				-- left by a *previous Studio session* can never be a live production
				-- server (those always own game.JobId, never "studio-" prefixed), so
				-- it's safe to take over immediately instead of paying the full
				-- stale-lock wait -- this can't weaken the lock for real servers since
				-- IsStudio() is false there.
				local staleStudioLock = RunService:IsStudio()
					and lock ~= nil
					and lock.owner ~= SESSION_ID
					and lock.owner:sub(1, #STUDIO_OWNER_PREFIX) == STUDIO_OWNER_PREFIX
				free = lock == nil
					or lock.owner == SESSION_ID
					or (os.time() - lock.at) >= LOCK_STALE_SECONDS
					or staleStudioLock
				if not free and not forceSteal then
					return nil
				end
				visit.stamped = true -- some attempt tried to write our lock
				wrote = true
				written = unwrapProfile(old)
				-- Back on this server before the last visit's final save landed
				-- (the lock is still ours): store its final state with the stamp.
				-- Any other lock value means another server has written since.
				local kept = latest[player.UserId]
				if kept and lock and lock.owner == SESSION_ID then
					written = mergeForSave(old, kept.profile, visit).profile
				end
				return {
					profile = written,
					lock = { owner = SESSION_ID, at = os.time(), visit = visit.id },
				}
			end)
			return seen
		end)
		if ok then
			everSucceeded = true
			data = result
			loaded = if wrote then written else unwrapProfile(result)
			local kept = latest[player.UserId]
			if wrote and kept and kept.visit.id < visit.id then
				kept.visit.superseded = true
				latest[player.UserId] = nil
			end
			if free or forceSteal then
				break
			end
		else
			lastErr = result
		end
		if attempt < LOAD_ATTEMPTS then
			task.wait(LOAD_RETRY_BASE * (2 ^ (attempt - 1)))
		end
	end

	-- Nothing below yields before cache[player] is set, so this covers every write to it.
	if hasLeft(player) then
		if visit.stamped then
			releaseLock(key, visit)
		end
		return
	end

	if not everSucceeded then
		warn(
			("[Profiles] Failed to load profile for %s (%d) after %d attempt(s): %s -- "):format(
				player.Name,
				player.UserId,
				LOAD_ATTEMPTS,
				tostring(lastErr)
			) .. "using a temporary profile that will NOT be saved, so their real data isn't overwritten."
		)
		loadFailed[player] = true
		player:SetAttribute("ProfileLoadFailed", true)
		local p = defaultProfile()
		local kept = latest[player.UserId]
		if kept then
			-- Show what this server still holds; it stays held for a later visit.
			reconcile(p, kept.profile)
		end
		grantDefaultSkins(p)
		visits[player] = visit
		cache[player] = p
		loadedEvent:Fire(player, p)
		return
	end

	local lock = unwrapLock(data)
	local wasStaleStudioLock = RunService:IsStudio()
		and lock ~= nil
		and lock.owner ~= SESSION_ID
		and lock.owner:sub(1, #STUDIO_OWNER_PREFIX) == STUDIO_OWNER_PREFIX
	if lock and lock.owner ~= SESSION_ID and (os.time() - lock.at) < LOCK_STALE_SECONDS and not wasStaleStudioLock then
		warn(
			("[Profiles] %s (%d): session lock still held by %s after waiting -- proceeding anyway."):format(
				player.Name,
				player.UserId,
				tostring(lock.owner)
			)
		)
	end

	local p = defaultProfile()
	reconcile(p, loaded)
	grantDefaultSkins(p)
	visits[player] = visit
	cache[player] = p
	local kept = latest[player.UserId]
	if not kept or kept.visit.id < visit.id then
		latest[player.UserId] = { profile = p, visit = visit }
	end
	loadedEvent:Fire(player, p)
end

-- BindToClose waits on this: the last player leaving mid-load shuts the server
-- down before that load has released its lock.
local pendingLoads = 0
local shuttingDown = false
local function trackedLoad(player: Player)
	pendingLoads += 1
	load(player)
	-- BindToClose listed its players before this load finished.
	if shuttingDown then
		doSave(player, true)
	end
	pendingLoads -= 1
end

Players.PlayerAdded:Connect(trackedLoad)
for _, player in Players:GetPlayers() do
	task.spawn(trackedLoad, player) -- in case this module loads after players joined
end

Players.PlayerRemoving:Connect(function(player)
	doSave(player, true) -- final save; release the session lock
	cache[player] = nil
	visits[player] = nil
	loadFailed[player] = nil
	periodBest[player] = nil
	lastSaveAt[player] = nil
	saveScheduled[player] = nil
end)

task.spawn(function()
	while true do
		task.wait(AUTOSAVE_INTERVAL)
		if not apiAccessDisabled then
			for player in cache do
				if not loadFailed[player] then
					-- Don't blow the UpdateAsync request budget: stop issuing new
					-- saves this cycle once it's exhausted, pick the rest up next tick.
					local budget = DataStoreService:GetRequestBudgetForRequestType(UPDATE_REQUEST_TYPE)
					if budget < 1 then
						break
					end
					task.spawn(Profiles.save, player)
				end
			end
		end
	end
end)

game:BindToClose(function()
	if apiAccessDisabled then
		return
	end
	shuttingDown = true
	local players: { Player } = {}
	for player in cache do
		table.insert(players, player)
	end
	local remaining = #players
	for _, player in players do
		task.spawn(function()
			doSave(player, true) -- release the lock so the next server doesn't wait on us
			remaining -= 1
		end)
	end
	local deadline = os.clock() + SHUTDOWN_BUDGET
	while (remaining > 0 or pendingLoads > 0) and os.clock() < deadline do
		task.wait(0.1)
	end
	if remaining > 0 or pendingLoads > 0 then
		warn(
			("[Profiles] BindToClose timed out with %d profile(s) still saving, %d still loading"):format(
				remaining,
				pendingLoads
			)
		)
	end
end)

return Profiles
