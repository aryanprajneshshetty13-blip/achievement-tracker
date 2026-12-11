(() => {
  const safeMode = new URLSearchParams(window.location.search).get("safe") === "1";

  const CLIENT_PROFILE_KEY = "at_client_profile_v1";
  const CLIENT_SHARE_KEY = "at_client_share_v1";
  const MEDIA_DB_NAME = "at_client_media_v1";
  const MEDIA_STORE_NAME = "media";

  const state = {
    selectedAppId: "all",
    status: "unlocked",
    emulator: "all",
    sort: "recent",
    query: "",
    gameFilter: "",
    games: [],
    lastItems: [],
    showAllSpoilers: false,
    revealedIds: new Set(),
    profilePayload: null,
    serverDefaults: null,
    draftAvatarPreset: "trophy",
    draftBgPreset: "nebula",
    draftPinnedIds: [],
    memoryMedia: { avatar: "", background: "" },
  };

  function readJsonStorage(key, fallback) {
    try {
      const raw = window.localStorage.getItem(key);
      if (!raw) return fallback;
      const parsed = JSON.parse(raw);
      return parsed && typeof parsed === "object" ? parsed : fallback;
    } catch (_) {
      return fallback;
    }
  }

  function writeJsonStorage(key, value) {
    try {
      window.localStorage.setItem(key, JSON.stringify(value));
    } catch (_) {}
  }

  function removeStorageKey(key) {
    try {
      window.localStorage.removeItem(key);
    } catch (_) {}
  }

  function openMediaDb() {
    return new Promise((resolve, reject) => {
      if (typeof window.indexedDB === "undefined") {
        reject(new Error("IndexedDB unavailable"));
        return;
      }
      const req = window.indexedDB.open(MEDIA_DB_NAME, 1);
      req.onupgradeneeded = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains(MEDIA_STORE_NAME)) {
          db.createObjectStore(MEDIA_STORE_NAME);
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error || new Error("IndexedDB open error"));
    });
  }

  async function idbGetMedia(kind) {
    try {
      const db = await openMediaDb();
      return await new Promise((resolve) => {
        const tx = db.transaction(MEDIA_STORE_NAME, "readonly");
        const getReq = tx.objectStore(MEDIA_STORE_NAME).get(kind);
        getReq.onsuccess = () => resolve(typeof getReq.result === "string" ? getReq.result : "");
        getReq.onerror = () => resolve("");
      });
    } catch (_) {
      return state.memoryMedia[kind] || readJsonStorage(`at_client_media_${kind}`, "");
    }
  }

  async function idbSetMedia(kind, dataUri) {
    state.memoryMedia[kind] = dataUri || "";
    try {
      const db = await openMediaDb();
      await new Promise((resolve, reject) => {
        const tx = db.transaction(MEDIA_STORE_NAME, "readwrite");
        const store = tx.objectStore(MEDIA_STORE_NAME);
        if (dataUri) {
          store.put(dataUri, kind);
        } else {
          store.delete(kind);
        }
        tx.oncomplete = () => resolve();
        tx.onerror = () => reject(tx.error || new Error("IndexedDB write failed"));
      });
    } catch (_) {
      writeJsonStorage(`at_client_media_${kind}`, dataUri || "");
    }
  }

  async function idbDeleteMedia(kind) {
    await idbSetMedia(kind, "");
    removeStorageKey(`at_client_media_${kind}`);
  }

  const els = {
    profileHero: document.getElementById("profile-hero"),
    profileBgLayer: document.getElementById("profile-bg-layer"),
    profileDimLayer: document.getElementById("profile-dim-layer"),
    profileAvatarBox: document.getElementById("profile-avatar-box"),
    profileDisplayName: document.getElementById("profile-display-name"),
    profileHandleTag: document.getElementById("profile-handle-tag"),
    profileTitleBadge: document.getElementById("profile-title-badge"),
    profileBioText: document.getElementById("profile-bio-text"),
    profileStatusText: document.getElementById("profile-status-text"),
    pinnedGamesStrip: document.getElementById("pinned-games-strip"),
    profileSafeBadge: document.getElementById("profile-safe-badge"),
    customStyleTag: document.getElementById("custom-user-ui-style"),
    customWidgetSlot: document.getElementById("custom-ui-widget-slot"),
    statUnlocked: document.getElementById("stat-unlocked"),
    statCompletion: document.getElementById("stat-completion"),
    statGames: document.getElementById("stat-games"),
    statGamesMeta: document.getElementById("stat-games-meta"),
    statEmulators: document.getElementById("stat-emulators"),
    statLatestTime: document.getElementById("stat-latest-time"),
    statLatestMeta: document.getElementById("stat-latest-meta"),
    gamesList: document.getElementById("games-list"),
    gamesCountBadge: document.getElementById("games-count-badge"),
    gameFilterInput: document.getElementById("game-filter-input"),
    achievementsList: document.getElementById("achievements-list"),
    resultsSummary: document.getElementById("results-summary"),
    selectedGameBanner: document.getElementById("selected-game-banner"),
    btnClearGame: document.getElementById("btn-clear-game"),
    btnSpoilerToggle: document.getElementById("btn-spoiler-toggle"),
    searchInput: document.getElementById("search-input"),
    emulatorSelect: document.getElementById("emulator-select"),
    sortSelect: document.getElementById("sort-select"),
    livePill: document.getElementById("live-pill"),
    livePillText: document.getElementById("live-pill-text"),
    toastContainer: document.getElementById("toast-container"),
  };

  function escapeHtml(str) {
    return String(str ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function emuClass(emulator) {
    const key = String(emulator || "").toLowerCase();
    if (key === "goldberg") return "emu-goldberg";
    if (key === "gse") return "emu-gse";
    if (key === "rune") return "emu-rune";
    if (key === "codex") return "emu-codex";
    return "";
  }

  function formatEpoch(epoch) {
    if (!epoch || Number(epoch) <= 0) return "Unlocked (no timestamp)";
    const date = new Date(Number(epoch) * 1000);
    return date.toLocaleString(undefined, {
      year: "numeric",
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  let chimeAudioCtx = null;

  function playUnlockChime(chimeName) {
    if (!chimeName || chimeName === "silent") return;
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    try {
      if (!chimeAudioCtx) {
        chimeAudioCtx = new AudioCtx();
      }
      if (chimeAudioCtx.state === "suspended") {
        chimeAudioCtx.resume().catch(() => {});
      }
      const ctx = chimeAudioCtx;
      const now = ctx.currentTime;

      const scheduleNote = (freq, startOffset, duration, type = "triangle", gainPeak = 0.12) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = type;
        osc.frequency.setValueAtTime(freq, now + startOffset);
        gain.gain.setValueAtTime(0.0001, now + startOffset);
        gain.gain.exponentialRampToValueAtTime(gainPeak, now + startOffset + 0.015);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + startOffset + duration);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(now + startOffset);
        osc.stop(now + startOffset + duration + 0.02);
      };

      if (chimeName === "retro_coin") {
        scheduleNote(987.77, 0.0, 0.09, "square", 0.06);
        scheduleNote(1318.51, 0.08, 0.24, "square", 0.06);
      } else if (chimeName === "hollow_bell") {
        scheduleNote(392.0, 0.0, 0.65, "sine", 0.14);
        scheduleNote(587.33, 0.02, 0.55, "sine", 0.08);
        scheduleNote(784.0, 0.04, 0.45, "triangle", 0.05);
      } else if (chimeName === "crystal") {
        scheduleNote(880.0, 0.0, 0.22, "sine", 0.1);
        scheduleNote(1174.66, 0.07, 0.24, "sine", 0.1);
        scheduleNote(1396.91, 0.14, 0.26, "sine", 0.1);
        scheduleNote(1760.0, 0.21, 0.38, "sine", 0.11);
      } else {
        // Default: gold_fanfare
        scheduleNote(523.25, 0.0, 0.16, "triangle", 0.12);
        scheduleNote(659.25, 0.09, 0.18, "triangle", 0.12);
        scheduleNote(783.99, 0.18, 0.2, "triangle", 0.12);
        scheduleNote(1046.5, 0.28, 0.42, "triangle", 0.14);
      }
    } catch (_) {}
  }

  const RARITY_LABELS = {
    ultra_rare: "Ultra Rare",
    very_rare: "Very Rare",
    rare: "Rare",
    uncommon: "Uncommon",
    common: "Common",
  };

  function rarityBadgeHtml(item) {
    if (item.rarity_pct === null || item.rarity_pct === undefined) return "";
    const pct = Number(item.rarity_pct);
    const tier = RARITY_LABELS[item.rarity_tier] ? item.rarity_tier : "common";
    const label = RARITY_LABELS[tier];
    return `<span class="rarity-badge tier-${escapeHtml(tier)}" title="Steam global unlock rate">${escapeHtml(label)} · ${pct.toFixed(1)}%</span>`;
  }

  function showInAppToast(title, body) {
    const item = document.createElement("div");
    item.className = "toast-item";
    item.innerHTML = `
      <div class="toast-title">${escapeHtml(title)}</div>
      <div class="toast-body">${escapeHtml(body)}</div>
    `;
    els.toastContainer.appendChild(item);
    setTimeout(() => item.remove(), 5500);
  }

  async function apiJson(url, options = {}) {
    const res = await fetch(url, options);
    if (res.status === 401) {
      window.location.assign("/login");
      throw new Error("Authentication required.");
    }
    if (!res.ok) {
      let detail = res.statusText;
      try {
        const body = await res.json();
        detail = body.detail || detail;
      } catch (_) {}
      throw new Error(detail);
    }
    return res.json();
  }

  async function loadAuthStatus() {
    try {
      const status = await apiJson("/api/auth/status");
      const userChip = document.getElementById("account-user-chip");
      const loginLink = document.getElementById("account-login-link");
      const logoutBtn = document.getElementById("btn-logout");
      const shareNote = document.getElementById("share-account-note");
      const socialAuthBanner = document.getElementById("social-auth-banner");
      const chatInputEl = document.getElementById("chat-input");
      const callJoinBtn = document.getElementById("btn-call-join");
      const isAuthed = Boolean(status.authenticated && status.user);
      if (isAuthed) {
        if (userChip) {
          userChip.textContent = status.user.display_name || status.user.email;
          userChip.title = `Signed in as ${status.user.email}`;
          userChip.classList.remove("hidden");
        }
        if (logoutBtn) logoutBtn.classList.remove("hidden");
        if (loginLink) loginLink.classList.add("hidden");
        if (shareNote) {
          shareNote.innerHTML = `<strong>Signed in as ${escapeHtml(status.user.display_name)}</strong> (${escapeHtml(status.user.email)}) — Watch links you publish belong to your Player ID.`;
        }
        if (socialAuthBanner) socialAuthBanner.classList.add("hidden");
        if (chatInputEl) chatInputEl.disabled = false;
        if (callJoinBtn) callJoinBtn.disabled = false;
      } else {
        if (userChip) userChip.classList.add("hidden");
        if (logoutBtn) logoutBtn.classList.add("hidden");
        if (loginLink) loginLink.classList.remove("hidden");
        if (shareNote) {
          shareNote.innerHTML = `<strong>Guest Mode:</strong> Creating a Player ID is optional — share right now as a guest, or <a class="link-btn" href="/login?mode=signup">Create / Sign In ID</a> to attach your player identity.`;
        }
        if (socialAuthBanner) socialAuthBanner.classList.remove("hidden");
        if (chatInputEl) chatInputEl.disabled = true;
        if (callJoinBtn) callJoinBtn.disabled = true;
      }
    } catch (_) {}
  }

  async function loadStats() {
    const stats = await apiJson("/api/stats");
    els.statUnlocked.textContent = stats.unlocked_achievements.toLocaleString();
    const rareNote = stats.ultra_rare_unlocked > 0 ? ` · ${stats.ultra_rare_unlocked} ultra rare` : "";
    els.statCompletion.textContent = `${stats.completion_pct}% of ${stats.total_achievements.toLocaleString()} tracked${rareNote}`;
    els.statGames.textContent = stats.total_games.toLocaleString();
    els.statGamesMeta.textContent = `${stats.games_with_achievements} with achievement files`;

    if (stats.emulators && stats.emulators.length > 0) {
      els.statEmulators.innerHTML = stats.emulators
        .map(
          (item) => `
            <span class="emu-badge ${emuClass(item.emulator)}">
              ${escapeHtml(item.emulator)}: ${item.unlocked}/${item.total}
            </span>
          `
        )
        .join("");
    } else {
      els.statEmulators.innerHTML = `<span class="muted">No achievements tracked yet</span>`;
    }

    if (stats.latest_unlock_at && stats.latest_unlock_at > 0) {
      els.statLatestTime.textContent = formatEpoch(stats.latest_unlock_at);
      els.statLatestMeta.textContent = "Most recent achievement timestamp";
    } else {
      els.statLatestTime.textContent = "—";
      els.statLatestMeta.textContent = "Waiting for unlocks";
    }
  }

  async function loadGames() {
    const data = await apiJson("/api/games");
    state.games = data.games || [];
    syncEmulatorSelectOptions();
    renderGames();
  }

  function syncEmulatorSelectOptions() {
    if (!els.emulatorSelect) return;
    const base = ["Goldberg", "GSE", "RUNE", "CODEX", "STEAMRIP"];
    const discovered = state.games
      .map((g) => String(g.emulator || "").trim())
      .filter((emu) => emu && !base.includes(emu));
    const options = ["all", ...base, ...Array.from(new Set(discovered)).sort()];
    const current = state.emulator || "all";
    els.emulatorSelect.innerHTML = options
      .map((val) => {
        const label = val === "all" ? "All Save Types" : val;
        return `<option value="${escapeHtml(val)}">${escapeHtml(label)}</option>`;
      })
      .join("");
    els.emulatorSelect.value = options.includes(current) ? current : "all";
    state.emulator = els.emulatorSelect.value;
  }

  function renderGames() {
    const term = state.gameFilter.trim().toLowerCase();
    const emuFilter = String(state.emulator || "all").trim().toLowerCase();
    const filtered = state.games.filter((g) => {
      if (emuFilter !== "all" && String(g.emulator || "").trim().toLowerCase() !== emuFilter) {
        return false;
      }
      if (!term) return true;
      return (
        g.app_id.toLowerCase().includes(term) ||
        g.display_name.toLowerCase().includes(term) ||
        (g.emulator || "").toLowerCase().includes(term)
      );
    });

    els.gamesCountBadge.textContent = String(filtered.length);

    const allCard = `
      <div class="game-item ${state.selectedAppId === "all" ? "active" : ""}" data-app-id="all">
        <div class="game-item-top">
          <span class="game-title">All Tracked Games</span>
        </div>
        <div class="game-meta-row">
          <span>${state.games.length} total folders</span>
          <span>Click a game to filter</span>
        </div>
      </div>
    `;

    const gameCards = filtered
      .map((g) => {
        const active = state.selectedAppId === g.app_id ? "active" : "";
        const coverHtml = g.cover_path
          ? `<img class="game-cover-thumb" src="${escapeHtml(g.cover_path)}" alt="${escapeHtml(g.display_name)}" loading="lazy" onerror="this.style.display='none'">`
          : "";
        return `
          <div class="game-item ${active}" data-app-id="${escapeHtml(g.app_id)}">
            ${coverHtml}
            <div class="game-item-top">
              <span class="game-title">${escapeHtml(g.display_name)}</span>
              <div class="game-actions">
                <button class="mini-btn btn-rename-game" data-app-id="${escapeHtml(g.app_id)}" type="button" title="Rename game">Edit</button>
                <button class="mini-btn btn-schema-game" data-app-id="${escapeHtml(g.app_id)}" type="button" title="Import achievement schema JSON">JSON</button>
              </div>
            </div>
            <div class="game-meta-row">
              <span>AppID ${escapeHtml(g.app_id)} · <span class="emu-badge ${emuClass(g.emulator)}">${escapeHtml(g.emulator || "Unknown")}</span></span>
              <strong>${g.unlocked_count}/${g.total_count}</strong>
            </div>
            <div class="progress-track">
              <div class="progress-fill" style="width: ${g.completion_pct}%"></div>
            </div>
          </div>
        `;
      })
      .join("");

    els.gamesList.innerHTML = allCard + gameCards;
  }

  async function loadAchievements() {
    const params = new URLSearchParams({
      status: state.status,
      sort: state.sort,
      limit: "400",
    });
    if (state.selectedAppId !== "all") params.set("app_id", state.selectedAppId);
    if (state.emulator !== "all") params.set("emulator", state.emulator);
    if (state.query.trim()) params.set("q", state.query.trim());

    const data = await apiJson(`/api/achievements?${params.toString()}`);
    const items = data.items || [];
    state.lastItems = items;

    const selectedGame = state.games.find((g) => g.app_id === state.selectedAppId);
    const scopeLabel = selectedGame ? `in ${selectedGame.display_name}` : "across all games";
    els.resultsSummary.textContent = `Showing ${items.length} of ${data.total.toLocaleString()} matching achievements ${scopeLabel}`;
    els.btnClearGame.classList.toggle("hidden", state.selectedAppId === "all");

    if (selectedGame) {
      const bannerImg = selectedGame.cover_path
        ? `<img class="selected-game-cover" src="${escapeHtml(selectedGame.cover_path)}" alt="${escapeHtml(selectedGame.display_name)}" onerror="this.style.display='none'">`
        : "";
      const acBannerHtml = selectedGame.anti_cheat_protected
        ? `
          <div class="anti-cheat-banner" id="game-anti-cheat-banner">
            <strong>Anti-Cheat Protected Game${selectedGame.anti_cheat_name ? ` (${escapeHtml(selectedGame.anti_cheat_name)})` : ""}:</strong>
            To keep your account safe, Achievement Tracker does not hook or record live achievements for games with anti-cheat.
          </div>
        `
        : `
          <div class="sentinel-bar">
            <span class="emu-badge ${selectedGame.live_hook_enabled ? "emu-gse" : ""}">
              ${selectedGame.live_hook_enabled ? "Tier 2 Live Sentinel: Enabled" : "Tier 2 Live Sentinel: Off"}
            </span>
            <button id="btn-toggle-live-sentinel" class="mini-btn" type="button" data-app-id="${escapeHtml(selectedGame.app_id)}" data-enabled="${selectedGame.live_hook_enabled ? "1" : "0"}">
              ${selectedGame.live_hook_enabled ? "Disable Live Sentinel" : "Enable Live Sentinel (Tier 2)"}
            </button>
          </div>
        `;
      els.selectedGameBanner.innerHTML = `
        ${bannerImg}
        <div class="selected-game-info">
          <h3>${escapeHtml(selectedGame.display_name)}</h3>
          <div class="ach-sub">
            <span>AppID ${escapeHtml(selectedGame.app_id)}</span>
            <span class="emu-badge ${emuClass(selectedGame.emulator)}">${escapeHtml(selectedGame.emulator || "Unknown")}</span>
            <strong>${selectedGame.unlocked_count} / ${selectedGame.total_count} (${selectedGame.completion_pct}%)</strong>
          </div>
          <div class="progress-track">
            <div class="progress-fill" style="width: ${selectedGame.completion_pct}%"></div>
          </div>
          ${acBannerHtml}
        </div>
      `;
      els.selectedGameBanner.classList.remove("hidden");
    } else {
      els.selectedGameBanner.classList.add("hidden");
      els.selectedGameBanner.innerHTML = "";
    }

    renderAchievementItems(items);
  }

  function renderAchievementItems(items) {
    if (!items || items.length === 0) {
      els.achievementsList.innerHTML = `
        <div class="empty-state">
          <p><strong>No achievements match the current filters.</strong></p>
          <p>Try switching to <em>All</em>, clearing search filters, or clicking <em>Rescan Saves</em>.</p>
        </div>
      `;
      return;
    }

    const trophySvg = `
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
        <path d="M8 21h8M12 17v4M7 4h10v6a5 5 0 0 1-10 0V4z"/>
        <path d="M7 6H4a2 2 0 0 0-2 2v1a3 3 0 0 0 3 3h2"/>
        <path d="M17 6h3a2 2 0 0 1 2 2v1a3 3 0 0 1-3 3h-2"/>
      </svg>
    `;

    els.achievementsList.innerHTML = items
      .map((item) => {
        const earnedClass = item.earned ? "earned" : "locked";
        const achKey = `${item.app_id}:${item.achievement_id}`;
        const isBlurred = Boolean(
          item.hidden && !item.earned && !state.showAllSpoilers && !state.revealedIds.has(achKey)
        );
        const showRawId = item.display_name && item.display_name !== item.achievement_id;
        const progressHtml =
          item.max_progress > 0
            ? `<span class="progress-chip">${item.cur_progress} / ${item.max_progress}</span>`
            : "";
        const rightHtml = item.earned
          ? `<span class="unlock-time">${escapeHtml(formatEpoch(item.unlocked_at))}</span>`
          : `<span class="locked-label">Locked</span>`;

        const iconHtml = item.icon_path
          ? `<img class="ach-icon-img" src="${escapeHtml(item.icon_path)}" alt="" loading="lazy" onerror="this.style.display='none';this.nextElementSibling.style.display='block'"><span style="display:none">${trophySvg}</span>`
          : trophySvg;

        const secretBadge = item.hidden
          ? `<span class="secret-badge">${isBlurred ? "Secret (Click to Reveal)" : "Secret"}</span>`
          : "";

        return `
          <article class="ach-card ${earnedClass} ${isBlurred ? "spoiler-blurred" : ""}" data-ach-key="${escapeHtml(achKey)}" title="${escapeHtml(item.source_file)}">
            <div class="ach-icon" aria-hidden="true">${iconHtml}</div>
            <div class="ach-main">
              <div class="ach-title-row">
                <span class="ach-name ${isBlurred ? "spoiler-text" : ""}">${escapeHtml(item.display_name || item.achievement_id)}</span>
                ${showRawId ? `<span class="ach-raw-id ${isBlurred ? "spoiler-text" : ""}">(${escapeHtml(item.achievement_id)})</span>` : ""}
                ${secretBadge}
                ${rarityBadgeHtml(item)}
              </div>
              ${item.description ? `<p class="ach-desc ${isBlurred ? "spoiler-text" : ""}">${escapeHtml(item.description)}</p>` : ""}
              <div class="ach-sub">
                <span>${escapeHtml(item.display_game_name)} (AppID ${escapeHtml(item.app_id)})</span>
                <span class="emu-badge ${emuClass(item.emulator)}">${escapeHtml(item.emulator)}</span>
                ${isBlurred ? `<span class="spoiler-hint">Click card to reveal spoiler</span>` : ""}
              </div>
            </div>
            <div class="ach-right">
              ${rightHtml}
              ${progressHtml}
            </div>
          </article>
        `;
      })
      .join("");
  }

  function presetAvatarSvg(preset) {
    const map = {
      trophy: '<path d="M8 21h8M12 17v4M7 4h10v6a5 5 0 0 1-10 0V4z"/><path d="M7 6H4a2 2 0 0 0-2 2v1a3 3 0 0 0 3 3h2"/><path d="M17 6h3a2 2 0 0 1 2 2v1a3 3 0 0 1-3 3h-2"/>',
      crown: '<path d="M3 18h18l-2-10-4 4-3-6-3 6-4-4-2 10z"/>',
      flame: '<path d="M12 3c2.5 3.2 5 5.4 5 9a5 5 0 1 1-10 0c0-2.1 1.1-4 2.4-5.6.3 1.4 1.2 2.1 2.1 2.1 0-2.1.5-3.9.5-5.5z"/>',
      knight: '<path d="M12 3l6 4v5c0 4.5-2.6 7.7-6 9-3.4-1.3-6-4.5-6-9V7l6-4z"/>',
      cyber: '<polygon points="12 2 20 7 20 17 12 22 4 17 4 7 12 2"/><circle cx="12" cy="12" r="3"/>',
      skull: '<circle cx="12" cy="10" r="6"/><path d="M9 19v-3h6v3"/><circle cx="10" cy="10" r="1"/><circle cx="14" cy="10" r="1"/>',
    };
    return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">${map[preset] || map.trophy}</svg>`;
  }

  function applyHeroVisuals(profile) {
    const presets = ["nebula", "ember", "cyber", "abyss", "emerald", "obsidian"];
    presets.forEach((p) => els.profileHero.classList.remove(`preset-${p}`));
    els.profileHero.classList.add(`preset-${profile.background_preset || "nebula"}`);

    els.profileHero.style.setProperty("--profile-accent", profile.accent_color || "#f5b942");
    els.profileHero.style.setProperty("--card-alpha", String((Number(profile.card_opacity ?? 88) / 100).toFixed(2)));

    if (profile.background_path) {
      const mode = profile.background_mode || "cover";
      els.profileBgLayer.style.backgroundImage = `url("${encodeURI(profile.background_path)}")`;
      els.profileBgLayer.style.backgroundSize = mode === "contain" ? "contain" : mode === "tile" ? "auto" : "cover";
      els.profileBgLayer.style.backgroundRepeat = mode === "tile" ? "repeat" : "no-repeat";
      els.profileBgLayer.style.filter = `blur(${Number(profile.background_blur ?? 2)}px)`;
    } else {
      els.profileBgLayer.style.backgroundImage = "none";
      els.profileBgLayer.style.filter = "none";
    }
    const dim = Math.max(0, Math.min(90, Number(profile.background_dim ?? 58))) / 100;
    els.profileDimLayer.style.background = `rgba(7, 10, 18, ${dim.toFixed(2)})`;
  }

  function renderProfileHero(payload) {
    const profile = payload.profile || {};
    const pinned = payload.pinned_games || [];
    const customUi = payload.custom_ui || {};

    els.profileDisplayName.textContent = profile.display_name || "Player One";
    els.profileHandleTag.textContent = profile.handle || "";
    els.profileTitleBadge.textContent = profile.title || "Achievement Hunter";
    els.profileBioText.textContent = profile.bio || "";
    els.profileStatusText.textContent = profile.status_text || "";

    const frames = ["gold", "neon", "emerald", "crimson", "minimal", "none"];
    frames.forEach((f) => els.profileAvatarBox.classList.remove(`frame-${f}`));
    els.profileAvatarBox.classList.add(`frame-${profile.avatar_frame || "gold"}`);
    els.profileAvatarBox.innerHTML = profile.avatar_path
      ? `<img src="${escapeHtml(profile.avatar_path)}" alt="Player avatar">`
      : presetAvatarSvg(profile.avatar_preset || "trophy");

    applyHeroVisuals(profile);

    els.pinnedGamesStrip.innerHTML = pinned.length
      ? pinned
          .map(
            (g) => `
            <div class="pinned-chip">
              ${g.cover_path ? `<img src="${escapeHtml(g.cover_path)}" alt="${escapeHtml(g.display_name)}" onerror="this.style.display='none'">` : ""}
              <div>
                <strong>${escapeHtml(g.display_name)}</strong>
                <span>${g.unlocked_count}/${g.total_count} (${g.completion_pct}%)</span>
              </div>
            </div>`
          )
          .join("")
      : `<span class="muted">Click Edit Avatar / BG to pin games</span>`;

    els.profileSafeBadge.classList.toggle("hidden", !safeMode);

    if (!safeMode && customUi.enabled) {
      els.customStyleTag.textContent = customUi.css || "";
      if (customUi.rendered_html) {
        els.customWidgetSlot.innerHTML = customUi.rendered_html;
        els.customWidgetSlot.classList.remove("hidden");
      } else {
        els.customWidgetSlot.innerHTML = "";
        els.customWidgetSlot.classList.add("hidden");
      }
    } else {
      els.customStyleTag.textContent = "";
      els.customWidgetSlot.innerHTML = "";
      els.customWidgetSlot.classList.add("hidden");
    }
  }

  function buildClientProfileState(defaultsPayload, avatarData, bgData) {
    const baseProf = defaultsPayload?.profile || {};
    const localOverrides = readJsonStorage(CLIENT_PROFILE_KEY, {});
    const merged = {
      ...baseProf,
      ...localOverrides,
      avatar_path: avatarData || "",
      background_path: bgData || "",
    };
    const games = (state.games && state.games.length) ? state.games : (defaultsPayload?.games || []);
    const byId = new Map(games.map((g) => [g.app_id, g]));
    let pinnedGames = (merged.pinned_app_ids || []).map((id) => byId.get(id)).filter(Boolean);
    if (!pinnedGames.length) {
      pinnedGames = games.slice(0, 3);
    }
    return { merged, games, pinnedGames };
  }

  async function buildPublishProfileBody() {
    const defaults = state.serverDefaults || (await apiJson("/api/profile/defaults"));
    const avatarData = await idbGetMedia("avatar");
    const bgData = await idbGetMedia("background");
    const { merged } = buildClientProfileState(defaults, avatarData, bgData);
    return {
      display_name: merged.display_name,
      handle: merged.handle,
      title: merged.title,
      bio: merged.bio,
      status_text: merged.status_text,
      avatar_preset: merged.avatar_preset,
      background_preset: merged.background_preset,
      accent_color: merged.accent_color,
      avatar_frame: merged.avatar_frame,
      background_mode: merged.background_mode,
      background_blur: merged.background_blur,
      background_dim: merged.background_dim,
      card_opacity: merged.card_opacity,
      pinned_app_ids: merged.pinned_app_ids || [],
      custom_css: merged.custom_css || "",
      custom_html: merged.custom_html || "",
      ui_code_enabled: merged.ui_code_enabled !== false,
      apply_ui_to_dashboard: merged.apply_ui_to_dashboard !== false,
      apply_ui_to_watch: merged.apply_ui_to_watch !== false,
      unlock_chime: merged.unlock_chime || "gold_fanfare",
      hide_spoilers_for_viewers: merged.hide_spoilers_for_viewers !== false,
      avatar_data: avatarData || "",
      background_data: bgData || "",
    };
  }

  async function syncPublishedWatchShareIfAny() {
    const creds = readJsonStorage(CLIENT_SHARE_KEY, null);
    if (!creds || !creds.share_id || !creds.manage_secret) return null;
    try {
      const profileBody = await buildPublishProfileBody();
      const res = await apiJson("/api/share/publish", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          share_id: creds.share_id,
          manage_secret: creds.manage_secret,
          profile: profileBody,
        }),
      });
      if (res.share?.token && res.manage_secret) {
        writeJsonStorage(CLIENT_SHARE_KEY, {
          share_id: res.share.token,
          manage_secret: res.manage_secret,
        });
      }
      return res;
    } catch (_) {
      return null;
    }
  }

  async function publishClientWatchShare() {
    const creds = readJsonStorage(CLIENT_SHARE_KEY, null) || {};
    const profileBody = await buildPublishProfileBody();
    const res = await apiJson("/api/share/publish", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        share_id: creds.share_id || null,
        manage_secret: creds.manage_secret || null,
        profile: profileBody,
      }),
    });
    if (res.share?.token && res.manage_secret) {
      writeJsonStorage(CLIENT_SHARE_KEY, {
        share_id: res.share.token,
        manage_secret: res.manage_secret,
      });
    }
    return res;
  }

  async function loadProfile() {
    const creds = readJsonStorage(CLIENT_SHARE_KEY, null) || {};
    const query = creds.share_id ? `?share_id=${encodeURIComponent(creds.share_id)}` : "";
    const defaultsPayload = await apiJson(`/api/profile/defaults${query}`);
    state.serverDefaults = defaultsPayload;

    const [avatarData, bgData] = await Promise.all([idbGetMedia("avatar"), idbGetMedia("background")]);
    const { merged, games, pinnedGames } = buildClientProfileState(defaultsPayload, avatarData, bgData);

    let customUi = { enabled: false, css: "", rendered_html: "" };
    const wantCustom = merged.ui_code_enabled !== false && merged.apply_ui_to_dashboard !== false;
    if (!safeMode && wantCustom && (merged.custom_css || merged.custom_html)) {
      try {
        const preview = await apiJson("/api/profile/preview", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            custom_css: merged.custom_css || "",
            custom_html: merged.custom_html || "",
            profile: merged,
          }),
        });
        customUi = {
          enabled: true,
          css: preview.css || "",
          rendered_html: preview.rendered_html || "",
        };
      } catch (_) {}
    }

    const clientPayload = {
      ...defaultsPayload,
      profile: merged,
      games,
      pinned_games: pinnedGames,
      custom_ui: customUi,
    };
    state.profilePayload = clientPayload;
    renderProfileHero(clientPayload);
    return clientPayload;
  }

  async function refreshAll() {
    await Promise.all([loadAuthStatus(), loadProfile(), loadStats(), loadGames(), loadAchievements()]);
  }

  function openModal(id) {
    document.getElementById(id).classList.remove("hidden");
  }

  function closeModal(id) {
    document.getElementById(id).classList.add("hidden");
    if (id === "uicode-modal" && !safeMode) {
      els.customStyleTag.textContent = state.profilePayload?.custom_ui?.enabled
        ? state.profilePayload.custom_ui.css || ""
        : "";
    }
  }

  async function openWatchersModal() {
    try {
      const data = await apiJson("/api/watchers");
      const container = document.getElementById("watchers-list");
      container.innerHTML = (data.targets || [])
        .map((t) => {
          const statusLabel = t.watching
            ? `<span class="emu-badge emu-gse">Watching</span>`
            : t.exists
            ? `<span class="emu-badge emu-codex">Exists</span>`
            : `<span class="emu-badge">Not Found</span>`;
          return `
            <div class="watcher-row">
              <div>
                <div><strong>${escapeHtml(t.emulator)}</strong></div>
                <div class="watcher-path">${escapeHtml(t.path)}</div>
              </div>
              ${statusLabel}
            </div>
          `;
        })
        .join("");
      openModal("watchers-modal");
    } catch (err) {
      showInAppToast("Watch Folders Error", err.message);
    }
  }

  function openRenameModal(appId) {
    const game = state.games.find((g) => g.app_id === appId);
    document.getElementById("rename-app-id").value = appId;
    document.getElementById("rename-app-label").textContent = appId;
    document.getElementById("rename-input").value = game?.custom_name || "";
    openModal("rename-modal");
    document.getElementById("rename-input").focus();
  }

  function openSchemaModal(appId) {
    document.getElementById("schema-app-id").value = appId;
    document.getElementById("schema-app-label").textContent = appId;
    document.getElementById("schema-file").value = "";
    document.getElementById("schema-textarea").value = "";
    document.getElementById("schema-error").classList.add("hidden");
    openModal("schema-modal");
  }

  function connectEventStream() {
    if (typeof EventSource === "undefined") return;
    const source = new EventSource("/api/events");

    source.onmessage = async (event) => {
      try {
        const payload = JSON.parse(event.data);
        if (payload.type === "connected") {
          els.livePill.classList.toggle("online", Boolean(payload.watcher_active));
          els.livePill.classList.toggle("offline", !payload.watcher_active);
          els.livePillText.textContent = payload.watcher_active ? "Watcher Live" : "Dashboard Only";
        } else if (payload.type === "unlock") {
          playUnlockChime(state.profilePayload?.profile?.unlock_chime || "gold_fanfare");
          const pctNote = payload.rarity_pct !== null && payload.rarity_pct !== undefined
            ? ` [${Number(payload.rarity_pct).toFixed(1)}% Global]`
            : "";
          showInAppToast(
            `Achievement Unlocked (${payload.emulator})`,
            `${payload.game_name}: ${payload.display_name}${pctNote}`
          );
          await refreshAll();
        } else if (payload.type === "chat_message" && payload.message) {
          appendChatMessage(payload.message);
        } else if (payload.type === "call_signal") {
          await handleCallSignal(payload);
        } else if (payload.type === "scan_complete" || payload.type === "metadata_updated" || payload.type === "profile_updated") {
          await refreshAll();
        }
      } catch (_) {}
    };

    source.onerror = () => {
      els.livePill.classList.remove("online");
      els.livePill.classList.add("offline");
      els.livePillText.textContent = "Reconnecting...";
    };
  }

  // Event listeners
  els.gamesList.addEventListener("click", (e) => {
    const renameBtn = e.target.closest(".btn-rename-game");
    if (renameBtn) {
      e.stopPropagation();
      openRenameModal(renameBtn.dataset.appId);
      return;
    }
    const schemaBtn = e.target.closest(".btn-schema-game");
    if (schemaBtn) {
      e.stopPropagation();
      openSchemaModal(schemaBtn.dataset.appId);
      return;
    }
    const card = e.target.closest(".game-item");
    if (card) {
      state.selectedAppId = card.dataset.appId;
      renderGames();
      loadAchievements();
    }
  });

  els.gameFilterInput.addEventListener("input", () => {
    state.gameFilter = els.gameFilterInput.value;
    renderGames();
  });

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.status = btn.dataset.status;
      loadAchievements();
    });
  });

  let searchDebounce = null;
  els.searchInput.addEventListener("input", () => {
    clearTimeout(searchDebounce);
    searchDebounce = setTimeout(() => {
      state.query = els.searchInput.value;
      loadAchievements();
    }, 150);
  });

  els.emulatorSelect.addEventListener("change", () => {
    state.emulator = els.emulatorSelect.value;
    if (state.selectedAppId !== "all" && state.emulator !== "all") {
      const selected = state.games.find((g) => g.app_id === state.selectedAppId);
      if (selected && String(selected.emulator || "").trim().toLowerCase() !== state.emulator.toLowerCase()) {
        state.selectedAppId = "all";
      }
    }
    renderGames();
    loadAchievements();
  });

  els.sortSelect.addEventListener("change", () => {
    state.sort = els.sortSelect.value;
    loadAchievements();
  });

  els.btnClearGame.addEventListener("click", () => {
    state.selectedAppId = "all";
    renderGames();
    loadAchievements();
  });

  if (els.btnSpoilerToggle) {
    els.btnSpoilerToggle.addEventListener("click", () => {
      state.showAllSpoilers = !state.showAllSpoilers;
      els.btnSpoilerToggle.classList.toggle("active", state.showAllSpoilers);
      els.btnSpoilerToggle.setAttribute("aria-pressed", state.showAllSpoilers ? "true" : "false");
      els.btnSpoilerToggle.textContent = state.showAllSpoilers ? "Hide Secret Spoilers" : "Show Secret Spoilers";
      renderAchievementItems(state.lastItems);
    });
  }

  els.achievementsList.addEventListener("click", (e) => {
    const card = e.target.closest(".ach-card.spoiler-blurred");
    if (!card || !card.dataset.achKey) return;
    state.revealedIds.add(card.dataset.achKey);
    renderAchievementItems(state.lastItems);
  });

  async function openSettingsModal() {
    document.getElementById("settings-error").classList.add("hidden");
    document.getElementById("steam-api-key-input").value = "";
    const statusEl = document.getElementById("settings-key-status");
    try {
      const data = await apiJson("/api/settings");
      if (data.has_steam_api_key) {
        statusEl.className = "emu-badge emu-gse";
        statusEl.textContent = `Configured (${data.masked_steam_api_key}) via ${data.steam_api_key_source}`;
      } else {
        statusEl.className = "emu-badge";
        statusEl.textContent = "Not configured (offline/ID mode)";
      }
    } catch (_) {
      statusEl.className = "emu-badge";
      statusEl.textContent = "Unavailable";
    }
    openModal("settings-modal");
  }

  function updateProfileModalMediaPreviews(profile) {
    const avatarPrev = document.getElementById("prof-avatar-preview");
    const avatarStatus = document.getElementById("prof-avatar-status");
    const frame = document.getElementById("prof-avatar-frame").value || "gold";
    ["gold", "neon", "emerald", "crimson", "minimal", "none"].forEach((f) => avatarPrev.classList.remove(`frame-${f}`));
    avatarPrev.classList.add(`frame-${frame}`);
    avatarPrev.innerHTML = profile.avatar_path
      ? `<img src="${escapeHtml(profile.avatar_path)}" alt="Avatar preview">`
      : presetAvatarSvg(state.draftAvatarPreset || "trophy");
    if (avatarStatus) {
      avatarStatus.textContent = profile.avatar_path ? "Custom photo saved (this client)" : "Using badge preset";
    }

    const bgPrev = document.getElementById("prof-bg-preview");
    const bgStatus = document.getElementById("prof-bg-status");
    ["nebula", "ember", "cyber", "abyss", "emerald", "obsidian"].forEach((p) => bgPrev.classList.remove(`preset-${p}`));
    bgPrev.classList.add(`preset-${state.draftBgPreset || "nebula"}`);
    if (profile.background_path) {
      const mode = document.getElementById("prof-bg-mode").value || "cover";
      bgPrev.style.backgroundImage = `url("${encodeURI(profile.background_path)}")`;
      bgPrev.style.backgroundSize = mode === "contain" ? "contain" : mode === "tile" ? "auto" : "cover";
      bgPrev.style.backgroundRepeat = mode === "tile" ? "repeat" : "no-repeat";
    } else {
      bgPrev.style.backgroundImage = "";
    }
    if (bgStatus) {
      bgStatus.textContent = profile.background_path ? "Custom wallpaper saved (this client)" : "Using gradient preset";
    }
  }

  async function openProfileModal() {
    const data = state.profilePayload || (await loadProfile());
    const prof = data.profile || {};
    const opts = data.options || {};
    document.getElementById("profile-error").classList.add("hidden");

    document.getElementById("prof-display-name").value = prof.display_name || "";
    document.getElementById("prof-handle").value = prof.handle || "";
    document.getElementById("prof-title").value = prof.title || "";
    document.getElementById("prof-status").value = prof.status_text || "";
    document.getElementById("prof-bio").value = prof.bio || "";
    document.getElementById("prof-avatar-frame").value = prof.avatar_frame || "gold";
    document.getElementById("prof-bg-mode").value = prof.background_mode || "cover";
    document.getElementById("prof-unlock-chime").value = prof.unlock_chime || "gold_fanfare";
    document.getElementById("prof-hide-spoilers").checked = prof.hide_spoilers_for_viewers !== false;

    const blur = Number(prof.background_blur ?? 2);
    const dim = Number(prof.background_dim ?? 58);
    const opacity = Number(prof.card_opacity ?? 88);
    document.getElementById("prof-bg-blur").value = String(blur);
    document.getElementById("prof-blur-val").textContent = `${blur}px`;
    document.getElementById("prof-bg-dim").value = String(dim);
    document.getElementById("prof-dim-val").textContent = `${dim}%`;
    document.getElementById("prof-card-opacity").value = String(opacity);
    document.getElementById("prof-opacity-val").textContent = `${opacity}%`;
    document.getElementById("prof-accent-color").value = prof.accent_color || "#f5b942";
    document.getElementById("prof-accent-hex").textContent = prof.accent_color || "#f5b942";

    state.draftAvatarPreset = prof.avatar_preset || "trophy";
    state.draftBgPreset = prof.background_preset || "nebula";
    state.draftPinnedIds = [...(prof.pinned_app_ids || [])];

    const renderAvatarChips = () => {
      document.getElementById("prof-avatar-presets").innerHTML = (opts.avatar_presets || ["trophy", "knight", "flame", "crown", "cyber", "skull"])
        .map((p) => `<button type="button" class="chip-btn ${state.draftAvatarPreset === p ? "active" : ""}" data-avatar-preset="${escapeHtml(p)}">${escapeHtml(p)}</button>`)
        .join("");
    };
    const renderBgChips = () => {
      document.getElementById("prof-bg-presets").innerHTML = (opts.background_presets || ["nebula", "ember", "cyber", "abyss", "emerald", "obsidian"])
        .map((p) => `<button type="button" class="chip-btn ${state.draftBgPreset === p ? "active" : ""}" data-bg-preset="${escapeHtml(p)}">${escapeHtml(p)}</button>`)
        .join("");
    };
    renderAvatarChips();
    renderBgChips();

    const games = (state.games && state.games.length) ? state.games : (data.games || []);
    const pinContainer = document.getElementById("prof-pinned-picker");
    pinContainer.innerHTML = games.length
      ? games
          .map((g) => {
            const selected = state.draftPinnedIds.includes(g.app_id) ? "selected" : "";
            return `<button type="button" class="pin-option ${selected}" data-pin-app="${escapeHtml(g.app_id)}">${escapeHtml(g.display_name)} (${g.unlocked_count}/${g.total_count})</button>`;
          })
          .join("")
      : `<span class="muted">No games scanned yet. Click Rescan Saves first.</span>`;

    document.getElementById("prof-avatar-file").value = "";
    document.getElementById("prof-bg-file").value = "";
    updateProfileModalMediaPreviews(prof);
    openModal("profile-modal");
  }

  async function refreshUiCodePreview() {
    const css = document.getElementById("ui-custom-css").value;
    const html = document.getElementById("ui-custom-html").value;
    const stage = document.getElementById("ui-code-preview");
    try {
      const res = await apiJson("/api/profile/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          custom_css: css,
          custom_html: html,
          profile: state.profilePayload?.profile || null,
        }),
      });
      if (!safeMode) {
        els.customStyleTag.textContent = res.css || "";
      }
      stage.innerHTML = res.rendered_html || `<span class="muted">No HTML widget content yet (Custom CSS still previews live).</span>`;
    } catch (err) {
      stage.innerHTML = `<span class="muted">${escapeHtml(err.message)}</span>`;
    }
  }

  async function openUiCodeModal() {
    const data = state.profilePayload || (await loadProfile());
    const prof = data.profile || {};
    const presets = data.ui_presets || {};
    const suggestions = data.ui_suggestions || [];
    document.getElementById("uicode-error").classList.add("hidden");

    document.getElementById("ui-code-enabled").checked = prof.ui_code_enabled !== false;
    document.getElementById("ui-apply-dashboard").checked = prof.apply_ui_to_dashboard !== false;
    document.getElementById("ui-apply-watch").checked = prof.apply_ui_to_watch !== false;
    document.getElementById("ui-custom-css").value = prof.custom_css || "";
    document.getElementById("ui-custom-html").value = prof.custom_html || "";

    document.getElementById("ui-preset-buttons").innerHTML = Object.entries(presets)
      .map(([key, item]) => `<button type="button" class="chip-btn" data-ui-preset="${escapeHtml(key)}">${escapeHtml(item.label || key)}</button>`)
      .join("");

    document.getElementById("ui-suggestions-list").innerHTML = suggestions
      .map(
        (s) => `
        <article class="suggestion-card">
          <div class="suggestion-card-top">
            <strong>${escapeHtml(s.title)}</strong>
            <span class="suggestion-cat">${escapeHtml(s.category)}</span>
          </div>
          <p class="suggestion-desc">${escapeHtml(s.description)}</p>
          <button type="button" class="mini-btn suggestion-add-btn" data-ui-suggestion="${escapeHtml(s.id)}">+ Add to UI Code</button>
        </article>`
      )
      .join("");

    openModal("uicode-modal");
    await refreshUiCodePreview();
  }

  function updateShareModalUi(share) {
    document.getElementById("share-local-url").value = share.local_url || "";
    const statusPill = document.getElementById("share-live-status");
    const lanRow = document.getElementById("share-lan-row");
    const lanInput = document.getElementById("share-lan-url");
    const toggleBtn = document.getElementById("btn-toggle-live-share");

    if (share.running) {
      statusPill.className = "emu-badge emu-gse";
      statusPill.textContent = `LAN Live :${share.port}`;
      lanInput.value = share.lan_url || share.local_url || "";
      lanRow.classList.remove("hidden");
      toggleBtn.textContent = "Stop Live LAN Watch";
    } else {
      statusPill.className = "emu-badge";
      statusPill.textContent = "LAN Offline";
      lanInput.value = "";
      lanRow.classList.add("hidden");
      toggleBtn.textContent = "Start Live LAN Watch";
    }
  }

  async function openShareModal() {
    openModal("share-modal");
    try {
      const published = await publishClientWatchShare();
      updateShareModalUi(published.share || {});
    } catch (err) {
      const fallback = await apiJson("/api/share/status");
      updateShareModalUi(fallback.share || {});
      showInAppToast("Watch Link Warning", err.message);
    }
  }

  async function copyTextValue(val, label) {
    if (!val) return;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(val);
      } else {
        const tmp = document.createElement("textarea");
        tmp.value = val;
        document.body.appendChild(tmp);
        tmp.select();
        document.execCommand("copy");
        tmp.remove();
      }
      showInAppToast("Copied", `${label} copied to clipboard.`);
    } catch (_) {
      showInAppToast("Copy Manually", val);
    }
  }

  document.getElementById("btn-profile").addEventListener("click", openProfileModal);
  document.getElementById("btn-hero-edit-profile").addEventListener("click", openProfileModal);
  els.profileAvatarBox.addEventListener("click", openProfileModal);
  document.getElementById("btn-uicode").addEventListener("click", openUiCodeModal);
  document.getElementById("btn-hero-uicode").addEventListener("click", openUiCodeModal);
  document.getElementById("btn-share").addEventListener("click", openShareModal);
  document.getElementById("btn-hero-share").addEventListener("click", openShareModal);

  document.getElementById("prof-avatar-presets").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-avatar-preset]");
    if (!btn) return;
    state.draftAvatarPreset = btn.dataset.avatarPreset;
    document.querySelectorAll("#prof-avatar-presets .chip-btn").forEach((c) => c.classList.toggle("active", c === btn));
    updateProfileModalMediaPreviews(state.profilePayload?.profile || {});
  });

  document.getElementById("prof-bg-presets").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-bg-preset]");
    if (!btn) return;
    state.draftBgPreset = btn.dataset.bgPreset;
    document.querySelectorAll("#prof-bg-presets .chip-btn").forEach((c) => c.classList.toggle("active", c === btn));
    updateProfileModalMediaPreviews(state.profilePayload?.profile || {});
  });

  document.getElementById("prof-avatar-frame").addEventListener("change", () => {
    updateProfileModalMediaPreviews(state.profilePayload?.profile || {});
  });

  document.getElementById("prof-bg-mode").addEventListener("change", () => {
    updateProfileModalMediaPreviews(state.profilePayload?.profile || {});
  });

  document.getElementById("prof-bg-blur").addEventListener("input", (e) => {
    document.getElementById("prof-blur-val").textContent = `${e.target.value}px`;
  });
  document.getElementById("prof-bg-dim").addEventListener("input", (e) => {
    document.getElementById("prof-dim-val").textContent = `${e.target.value}%`;
  });
  document.getElementById("prof-card-opacity").addEventListener("input", (e) => {
    document.getElementById("prof-opacity-val").textContent = `${e.target.value}%`;
  });
  document.getElementById("prof-accent-color").addEventListener("input", (e) => {
    document.getElementById("prof-accent-hex").textContent = e.target.value;
  });

  document.getElementById("btn-preview-chime").addEventListener("click", () => {
    const selected = document.getElementById("prof-unlock-chime").value;
    if (selected === "silent") {
      showInAppToast("Chime Muted", "Unlock audio chimes are currently set to Silent.");
      return;
    }
    playUnlockChime(selected);
  });

  document.getElementById("prof-pinned-picker").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-pin-app]");
    if (!btn) return;
    const id = btn.dataset.pinApp;
    const idx = state.draftPinnedIds.indexOf(id);
    if (idx >= 0) {
      state.draftPinnedIds.splice(idx, 1);
      btn.classList.remove("selected");
    } else if (state.draftPinnedIds.length < 4) {
      state.draftPinnedIds.push(id);
      btn.classList.add("selected");
    } else {
      showInAppToast("Pin Limit", "You can feature up to 4 games at a time.");
    }
  });

  async function uploadProfileFile(kind, file) {
    if (!file) return;
    const errBox = document.getElementById("profile-error");
    errBox.classList.add("hidden");
    const fd = new FormData();
    fd.append("file", file);
    try {
      const res = await apiJson(`/api/profile/media/sanitize/${kind}`, { method: "POST", body: fd });
      await idbSetMedia(kind, res.data_uri || "");
      const payload = await loadProfile();
      updateProfileModalMediaPreviews(payload.profile || {});
      await syncPublishedWatchShareIfAny();
      showInAppToast("Saved Locally", `Uploaded ${kind} saved strictly on this client.`);
    } catch (err) {
      errBox.textContent = err.message;
      errBox.classList.remove("hidden");
    }
  }

  function wireMediaDropzone(dropzoneId, kind) {
    const dz = document.getElementById(dropzoneId);
    if (!dz) return;
    dz.addEventListener("dragover", (e) => {
      e.preventDefault();
      dz.classList.add("drag-over");
    });
    dz.addEventListener("dragleave", () => dz.classList.remove("drag-over"));
    dz.addEventListener("drop", (e) => {
      e.preventDefault();
      dz.classList.remove("drag-over");
      const file = e.dataTransfer?.files?.[0];
      if (file) uploadProfileFile(kind, file);
    });
  }

  wireMediaDropzone("prof-avatar-dropzone", "avatar");
  wireMediaDropzone("prof-bg-dropzone", "background");

  document.getElementById("prof-avatar-file").addEventListener("change", (e) => uploadProfileFile("avatar", e.target.files?.[0]));
  document.getElementById("prof-bg-file").addEventListener("change", (e) => uploadProfileFile("background", e.target.files?.[0]));

  document.getElementById("btn-clear-avatar").addEventListener("click", async () => {
    await idbDeleteMedia("avatar");
    const payload = await loadProfile();
    updateProfileModalMediaPreviews(payload.profile || {});
    await syncPublishedWatchShareIfAny();
    showInAppToast("Avatar Cleared", "Reverted to badge preset for this client.");
  });

  document.getElementById("btn-clear-bg").addEventListener("click", async () => {
    await idbDeleteMedia("background");
    const payload = await loadProfile();
    updateProfileModalMediaPreviews(payload.profile || {});
    await syncPublishedWatchShareIfAny();
    showInAppToast("Background Cleared", "Reverted to backdrop preset for this client.");
  });

  document.getElementById("profile-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errBox = document.getElementById("profile-error");
    errBox.classList.add("hidden");
    try {
      const existing = readJsonStorage(CLIENT_PROFILE_KEY, {});
      const updated = {
        ...existing,
        display_name: document.getElementById("prof-display-name").value.trim(),
        handle: document.getElementById("prof-handle").value.trim(),
        title: document.getElementById("prof-title").value.trim(),
        status_text: document.getElementById("prof-status").value.trim(),
        bio: document.getElementById("prof-bio").value.trim(),
        avatar_preset: state.draftAvatarPreset,
        background_preset: state.draftBgPreset,
        avatar_frame: document.getElementById("prof-avatar-frame").value,
        background_mode: document.getElementById("prof-bg-mode").value,
        background_blur: Number(document.getElementById("prof-bg-blur").value),
        background_dim: Number(document.getElementById("prof-bg-dim").value),
        card_opacity: Number(document.getElementById("prof-card-opacity").value),
        accent_color: document.getElementById("prof-accent-color").value,
        unlock_chime: document.getElementById("prof-unlock-chime").value,
        hide_spoilers_for_viewers: document.getElementById("prof-hide-spoilers").checked,
        pinned_app_ids: state.draftPinnedIds,
      };
      writeJsonStorage(CLIENT_PROFILE_KEY, updated);
      await loadProfile();
      await syncPublishedWatchShareIfAny();
      closeModal("profile-modal");
      showInAppToast("Client Profile Saved", "Saved on this client only.");
    } catch (err) {
      errBox.textContent = err.message;
      errBox.classList.remove("hidden");
    }
  });

  document.getElementById("btn-reset-profile").addEventListener("click", async () => {
    removeStorageKey(CLIENT_PROFILE_KEY);
    await Promise.all([idbDeleteMedia("avatar"), idbDeleteMedia("background")]);
    await loadProfile();
    await syncPublishedWatchShareIfAny();
    closeModal("profile-modal");
    showInAppToast("Profile Reset", "Restored normal default UI for this client.");
  });

  document.getElementById("ui-preset-buttons").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-ui-preset]");
    if (!btn) return;
    const preset = state.profilePayload?.ui_presets?.[btn.dataset.uiPreset];
    if (!preset) return;
    document.getElementById("ui-custom-css").value = preset.css || "";
    document.getElementById("ui-custom-html").value = preset.html || "";
    await refreshUiCodePreview();
  });

  document.getElementById("ui-suggestions-list").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-ui-suggestion]");
    if (!btn) return;
    const list = state.profilePayload?.ui_suggestions || [];
    const suggestion = list.find((item) => item.id === btn.dataset.uiSuggestion);
    if (!suggestion) return;

    const cssEl = document.getElementById("ui-custom-css");
    const htmlEl = document.getElementById("ui-custom-html");
    if (suggestion.css && !cssEl.value.includes(suggestion.css.trim())) {
      cssEl.value = cssEl.value.trim() ? `${cssEl.value.trim()}\n\n/* Suggestion: ${suggestion.title} */\n${suggestion.css}` : suggestion.css;
    }
    if (suggestion.html && !htmlEl.value.includes(suggestion.html.trim())) {
      htmlEl.value = htmlEl.value.trim() ? `${htmlEl.value.trim()}\n${suggestion.html}` : suggestion.html;
    }
    await refreshUiCodePreview();
    showInAppToast("Suggestion Added", `Added '${suggestion.title}' to your client UI editor.`);
  });

  document.getElementById("btn-preview-uicode").addEventListener("click", refreshUiCodePreview);

  document.getElementById("btn-reset-uicode").addEventListener("click", async () => {
    document.getElementById("ui-custom-css").value = "";
    document.getElementById("ui-custom-html").value = "";
    await refreshUiCodePreview();
  });

  document.getElementById("uicode-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errBox = document.getElementById("uicode-error");
    errBox.classList.add("hidden");
    try {
      const existing = readJsonStorage(CLIENT_PROFILE_KEY, {});
      const updated = {
        ...existing,
        ui_code_enabled: document.getElementById("ui-code-enabled").checked,
        apply_ui_to_dashboard: document.getElementById("ui-apply-dashboard").checked,
        apply_ui_to_watch: document.getElementById("ui-apply-watch").checked,
        custom_css: document.getElementById("ui-custom-css").value,
        custom_html: document.getElementById("ui-custom-html").value,
      };
      writeJsonStorage(CLIENT_PROFILE_KEY, updated);
      await loadProfile();
      await syncPublishedWatchShareIfAny();
      closeModal("uicode-modal");
      showInAppToast("Client UI Code Saved", "Applied only for this client & your Watch link.");
    } catch (err) {
      errBox.textContent = err.message;
      errBox.classList.remove("hidden");
    }
  });

  document.getElementById("btn-download-share-html").addEventListener("click", async () => {
    const btn = document.getElementById("btn-download-share-html");
    btn.disabled = true;
    try {
      const profileBody = await buildPublishProfileBody();
      const res = await fetch("/api/share/export.html", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ profile: profileBody }),
      });
      if (!res.ok) {
        throw new Error(`Export failed (${res.status})`);
      }
      const htmlBlob = await res.blob();
      const url = URL.createObjectURL(htmlBlob);
      const a = document.createElement("a");
      const safeName = (profileBody.display_name || "player").replace(/[^A-Za-z0-9_-]+/g, "_");
      a.href = url;
      a.download = `${safeName || "player"}-showcase.html`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      showInAppToast("Showcase Downloaded", "Saved portable sandboxed .html showcase.");
    } catch (err) {
      showInAppToast("Export Failed", err.message);
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById("btn-open-local-watch").addEventListener("click", () => {
    const url = document.getElementById("share-local-url").value;
    if (url) window.open(url, "_blank", "noopener,noreferrer");
  });

  document.getElementById("btn-copy-local-url").addEventListener("click", () => {
    copyTextValue(document.getElementById("share-local-url").value, "Local Watch URL");
  });

  document.getElementById("btn-copy-lan-url").addEventListener("click", () => {
    copyTextValue(document.getElementById("share-lan-url").value, "LAN Watch URL");
  });

  document.getElementById("btn-toggle-live-share").addEventListener("click", async () => {
    const btn = document.getElementById("btn-toggle-live-share");
    const currentlyRunning = document.getElementById("share-live-status").textContent.includes("Live");
    const creds = readJsonStorage(CLIENT_SHARE_KEY, null) || {};
    btn.disabled = true;
    try {
      if (!creds.share_id && !currentlyRunning) {
        await publishClientWatchShare();
      }
      const latestCreds = readJsonStorage(CLIENT_SHARE_KEY, null) || {};
      const res = await apiJson("/api/share/live", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          enabled: !currentlyRunning,
          share_id: latestCreds.share_id || null,
        }),
      });
      updateShareModalUi(res.share || {});
      showInAppToast(
        res.share?.running ? "LAN Watch Started" : "LAN Watch Stopped",
        res.share?.running
          ? `Share URL active on port ${res.share.port}`
          : "Spectator LAN server stopped."
      );
    } catch (err) {
      showInAppToast("Watch Server Error", err.message);
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById("btn-rotate-share-token").addEventListener("click", async () => {
    const creds = readJsonStorage(CLIENT_SHARE_KEY, null) || {};
    const profileBody = await buildPublishProfileBody();
    const res = await apiJson("/api/share/rotate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        share_id: creds.share_id || null,
        manage_secret: creds.manage_secret || null,
        profile: profileBody,
      }),
    });
    if (res.share?.token && res.manage_secret) {
      writeJsonStorage(CLIENT_SHARE_KEY, {
        share_id: res.share.token,
        manage_secret: res.manage_secret,
      });
    }
    updateShareModalUi(res.share || {});
    showInAppToast("Watch Link Rotated", "Previous watch URLs are now revoked.");
  });

  document.getElementById("btn-watchers").addEventListener("click", openWatchersModal);
  document.getElementById("btn-settings").addEventListener("click", openSettingsModal);

  document.getElementById("btn-test-toast").addEventListener("click", async () => {
    try {
      const res = await apiJson("/api/test-notification", { method: "POST" });
      if (res.sent) {
        playUnlockChime(state.profilePayload?.profile?.unlock_chime || "gold_fanfare");
      }
      showInAppToast(
        res.sent ? "Windows Toast Sent" : "Toast Skipped",
        res.sent
          ? "Check your Windows notification banner."
          : "Toast notifications are disabled or unavailable."
      );
    } catch (err) {
      showInAppToast("Notification Error", err.message);
    }
  });

  document.getElementById("btn-sync-metadata").addEventListener("click", async (e) => {
    const btn = document.getElementById("btn-sync-metadata");
    const force = Boolean(e && e.shiftKey);
    btn.disabled = true;
    btn.textContent = force ? "Refreshing All..." : "Syncing...";
    try {
      const res = await apiJson(`/api/metadata/sync?force=${force ? "true" : "false"}`, { method: "POST" });
      let rarityRes = null;
      try {
        rarityRes = await apiJson(`/api/metadata/rarity?force=${force ? "true" : "false"}`, { method: "POST" });
      } catch (_) {}
      await refreshAll();
      if (res.rate_limited || rarityRes?.rate_limited) {
        showInAppToast(
          "Steam Rate Limit",
          `Updated ${res.updated} game(s) & ${res.schemas_updated || 0} schema(s) before Steam returned 429. Click Sync Metadata again to resume.`
        );
      } else if (res.failed_offline > 0 && res.updated === 0 && (res.schemas_updated || 0) === 0 && (!rarityRes || rarityRes.achievements_updated === 0)) {
        showInAppToast(
          "Offline Mode",
          "Steam Storefront unreachable. Existing cached names, covers, and icons remain intact."
        );
      } else if (!force && res.checked === 0 && (res.schemas_checked || 0) === 0 && (!rarityRes || rarityRes.checked === 0)) {
        showInAppToast(
          "Metadata Up to Date",
          "All tracked games already have cached titles, icons, and rarity. Hold Shift + click Sync Metadata to force refresh all from Steam."
        );
      } else {
        const rarityNote = rarityRes && rarityRes.achievements_updated > 0
          ? ` and rarity for ${rarityRes.achievements_updated} achievement(s)`
          : "";
        showInAppToast(
          "Metadata Synced",
          `Checked ${res.checked} game(s); updated ${res.updated} title(s)/cover(s), ${res.schemas_updated || 0} schema(s)${rarityNote}.`
        );
      }
    } catch (err) {
      showInAppToast("Metadata Sync Failed", err.message);
    } finally {
      btn.disabled = false;
      btn.textContent = "Sync Metadata";
    }
  });

  document.getElementById("settings-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = document.getElementById("steam-api-key-input");
    const errBox = document.getElementById("settings-error");
    errBox.classList.add("hidden");
    const keyVal = input.value.trim();
    if (!keyVal) {
      errBox.textContent = "Enter a Steam Web API Key to save, or click Clear Saved Key.";
      errBox.classList.remove("hidden");
      return;
    }
    try {
      const res = await apiJson("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ steam_api_key: keyVal }),
      });
      closeModal("settings-modal");
      showInAppToast(
        "Steam API Key Saved",
        `Saved (${res.masked_steam_api_key}). Click Sync Metadata to fetch achievement names & icons.`
      );
    } catch (err) {
      errBox.textContent = err.message;
      errBox.classList.remove("hidden");
    }
  });

  document.getElementById("btn-clear-api-key").addEventListener("click", async () => {
    try {
      const res = await apiJson("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ steam_api_key: "" }),
      });
      await openSettingsModal();
      showInAppToast(
        "Saved Key Cleared",
        res.has_steam_api_key
          ? `Removed config.json key; STEAM_API_KEY env var (${res.masked_steam_api_key}) remains active.`
          : "Removed Steam Web API key from local config.json."
      );
    } catch (err) {
      showInAppToast("Settings Error", err.message);
    }
  });

  document.getElementById("btn-rescan").addEventListener("click", async () => {
    const btn = document.getElementById("btn-rescan");
    btn.disabled = true;
    btn.textContent = "Scanning...";
    try {
      const res = await apiJson("/api/scan", { method: "POST" });
      await refreshAll();
      showInAppToast(
        "Rescan Complete",
        `Scanned ${res.scan.files} files (${res.scan.unlocked} unlocked achievements).`
      );
    } catch (err) {
      showInAppToast("Rescan Failed", err.message);
    } finally {
      btn.disabled = false;
      btn.textContent = "Rescan Saves";
    }
  });

  document.querySelectorAll("[data-close]").forEach((btn) => {
    btn.addEventListener("click", () => closeModal(btn.dataset.close));
  });

  document.querySelectorAll(".modal").forEach((modal) => {
    modal.addEventListener("click", (e) => {
      if (e.target === modal) modal.classList.add("hidden");
    });
  });

  els.selectedGameBanner.addEventListener("click", async (e) => {
    const btn = e.target.closest("#btn-toggle-live-sentinel");
    if (!btn) return;
    const appId = btn.dataset.appId;
    const currentlyEnabled = btn.dataset.enabled === "1";
    const game = state.games.find((g) => g.app_id === appId);
    if (!currentlyEnabled) {
      document.getElementById("sentinel-app-id").value = appId;
      document.getElementById("sentinel-install-dir").value = game?.install_dir || "";
      document.getElementById("sentinel-exe-name").value = game?.exe_name || "";
      document.getElementById("sentinel-error").classList.add("hidden");
      openModal("sentinel-warning-modal");
      return;
    }
    try {
      await apiJson(`/api/games/${encodeURIComponent(appId)}/live-hook`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: false }),
      });
      await refreshAll();
      showInAppToast("Live Sentinel Disabled", `Stopped Tier 2 live hook for App ${appId}.`);
    } catch (err) {
      showInAppToast("Live Sentinel Error", err.message);
    }
  });

  document.getElementById("sentinel-warning-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const appId = document.getElementById("sentinel-app-id").value;
    const installDir = document.getElementById("sentinel-install-dir").value.trim();
    const exeName = document.getElementById("sentinel-exe-name").value.trim();
    const errBox = document.getElementById("sentinel-error");
    errBox.classList.add("hidden");
    try {
      const res = await apiJson(`/api/games/${encodeURIComponent(appId)}/live-hook`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          enabled: true,
          install_dir: installDir || null,
          exe_name: exeName || null,
        }),
      });
      closeModal("sentinel-warning-modal");
      await refreshAll();
      const note = res.sentinel?.message || "Tier 2 Live Sentinel enabled for offline single-player mode.";
      showInAppToast("Live Sentinel Enabled", note);
    } catch (err) {
      errBox.textContent = err.message;
      errBox.classList.remove("hidden");
    }
  });

  document.getElementById("rename-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const appId = document.getElementById("rename-app-id").value;
    const name = document.getElementById("rename-input").value;
    try {
      await apiJson(`/api/games/${encodeURIComponent(appId)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name }),
      });
      closeModal("rename-modal");
      await refreshAll();
    } catch (err) {
      showInAppToast("Rename Failed", err.message);
    }
  });

  document.getElementById("schema-file").addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    document.getElementById("schema-textarea").value = await file.text();
  });

  document.getElementById("schema-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const appId = document.getElementById("schema-app-id").value;
    const raw = document.getElementById("schema-textarea").value.trim();
    const errBox = document.getElementById("schema-error");
    errBox.classList.add("hidden");
    try {
      const res = await apiJson(`/api/games/${encodeURIComponent(appId)}/schema`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ raw }),
      });
      closeModal("schema-modal");
      await refreshAll();
      showInAppToast("Schema Imported", `Updated ${res.imported} achievement definitions for AppID ${appId}.`);
    } catch (err) {
      errBox.textContent = err.message;
      errBox.classList.remove("hidden");
    }
  });

  const logoutBtn = document.getElementById("btn-logout");
  if (logoutBtn) {
    logoutBtn.addEventListener("click", async () => {
      try {
        const res = await apiJson("/api/auth/logout", { method: "POST" });
        if (res.auth_required) {
          window.location.assign("/login");
          return;
        }
        await loadAuthStatus();
        showInAppToast("Signed Out", "Returned to optional Guest Mode.");
      } catch (_) {
        window.location.assign("/login");
      }
    });
  }

  // Shift+Tab Social Hub (Chat, WebRTC Call & Offline/Local Music System)
  const socialOverlay = document.getElementById("social-overlay");
  const chatMessagesEl = document.getElementById("chat-messages");
  const chatForm = document.getElementById("chat-form");
  const chatInput = document.getElementById("chat-input");
  const chatIdentityBadge = document.getElementById("chat-identity-badge");

  function appendChatMessage(msg) {
    if (!chatMessagesEl || !msg) return;
    if (chatMessagesEl.querySelector(`[data-msg-id="${msg.id}"]`)) return;
    const row = document.createElement("div");
    row.className = "chat-msg";
    if (msg.id) row.dataset.msgId = String(msg.id);
    const timeStr = msg.created_at ? new Date(msg.created_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "";
    row.innerHTML = `<span class="chat-msg-author">${escapeHtml(msg.sender_name || "Guest")}</span><span>${escapeHtml(msg.body || "")}</span><span class="chat-msg-time">${escapeHtml(timeStr)}</span>`;
    chatMessagesEl.appendChild(row);
    chatMessagesEl.scrollTop = chatMessagesEl.scrollHeight;
  }

  async function loadChatMessages() {
    if (chatInput && chatInput.disabled) {
      if (chatMessagesEl) {
        chatMessagesEl.innerHTML = `<div class="muted">Sign in or create an account to view and send chat messages.</div>`;
      }
      return;
    }
    try {
      const data = await apiJson("/api/chat/messages?room_id=global&limit=60");
      if (!chatMessagesEl) return;
      chatMessagesEl.innerHTML = "";
      (data.messages || []).forEach(appendChatMessage);
      if (chatIdentityBadge) {
        const chip = document.getElementById("account-user-chip");
        chatIdentityBadge.textContent = chip && !chip.classList.contains("hidden") ? chip.textContent : "Guest";
      }
    } catch (_) {}
  }

  function toggleSocialOverlay(forceOpen) {
    if (!socialOverlay) return;
    const isHidden = socialOverlay.classList.contains("hidden");
    const openNext = typeof forceOpen === "boolean" ? forceOpen : isHidden;
    socialOverlay.classList.toggle("hidden", !openNext);
    if (openNext) {
      loadChatMessages();
      if (chatInput) chatInput.focus();
    }
  }

  document.addEventListener("keydown", (e) => {
    if (e.shiftKey && e.key === "Tab") {
      e.preventDefault();
      toggleSocialOverlay();
    } else if (e.key === "Escape" && socialOverlay && !socialOverlay.classList.contains("hidden")) {
      toggleSocialOverlay(false);
    }
  });

  document.getElementById("btn-social-overlay")?.addEventListener("click", () => toggleSocialOverlay(true));
  document.getElementById("btn-close-social")?.addEventListener("click", () => toggleSocialOverlay(false));
  socialOverlay?.addEventListener("click", (e) => {
    if (e.target === socialOverlay) toggleSocialOverlay(false);
  });

  chatForm?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = chatInput.value.trim();
    if (!text) return;
    chatInput.value = "";
    try {
      const res = await apiJson("/api/chat/messages", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          room_id: "global",
          body: text,
          guest_name: state.profilePayload?.profile?.display_name || "Guest",
        }),
      });
      if (res.message) appendChatMessage(res.message);
    } catch (err) {
      showInAppToast("Chat Error", err.message);
    }
  });

  // WebRTC Voice Call (Peer-to-Peer Audio over Local Signaling)
  const callSenderId = `peer_${Math.random().toString(36).slice(2, 10)}`;
  let callPc = null;
  let callStream = null;
  let callMuted = false;
  const callStatusPill = document.getElementById("call-status-pill");
  const btnCallJoin = document.getElementById("btn-call-join");
  const btnCallMute = document.getElementById("btn-call-mute");
  const btnCallHangup = document.getElementById("btn-call-hangup");
  const callRemoteAudio = document.getElementById("call-remote-audio");

  function setCallUi(active, label) {
    if (callStatusPill) {
      callStatusPill.textContent = label;
      callStatusPill.className = active ? "emu-badge emu-gse" : "emu-badge";
    }
    btnCallJoin?.classList.toggle("hidden", active);
    btnCallMute?.classList.toggle("hidden", !active);
    btnCallHangup?.classList.toggle("hidden", !active);
  }

  async function sendCallSignal(kind, payload = {}) {
    await apiJson("/api/call/signal", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ room_id: "global", kind, sender_id: callSenderId, payload }),
    });
  }

  function ensurePeerConnection() {
    if (callPc) return callPc;
    callPc = new RTCPeerConnection({ iceServers: [] });
    if (callStream) {
      callStream.getTracks().forEach((t) => callPc.addTrack(t, callStream));
    }
    callPc.onicecandidate = (ev) => {
      if (ev.candidate) {
        sendCallSignal("ice", { candidate: ev.candidate }).catch(() => {});
      }
    };
    callPc.ontrack = (ev) => {
      if (callRemoteAudio && ev.streams[0]) {
        callRemoteAudio.srcObject = ev.streams[0];
      }
    };
    return callPc;
  }

  async function handleCallSignal(sig) {
    if (!sig || sig.sender_id === callSenderId || sig.room_id !== "global") return;
    if (sig.kind === "hangup") {
      if (callPc) {
        callPc.close();
        callPc = null;
      }
      if (callStream) setCallUi(true, "Waiting for peer...");
      return;
    }
    if (!callStream) return;
    const pc = ensurePeerConnection();
    if (sig.kind === "join") {
      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      await sendCallSignal("offer", { sdp: offer });
      setCallUi(true, "Connected");
    } else if (sig.kind === "offer" && sig.payload?.sdp) {
      await pc.setRemoteDescription(new RTCSessionDescription(sig.payload.sdp));
      const answer = await pc.createAnswer();
      await pc.setLocalDescription(answer);
      await sendCallSignal("answer", { sdp: answer });
      setCallUi(true, "Connected");
    } else if (sig.kind === "answer" && sig.payload?.sdp) {
      await pc.setRemoteDescription(new RTCSessionDescription(sig.payload.sdp));
      setCallUi(true, "Connected");
    } else if (sig.kind === "ice" && sig.payload?.candidate) {
      await pc.addIceCandidate(new RTCIceCandidate(sig.payload.candidate)).catch(() => {});
    }
  }

  btnCallJoin?.addEventListener("click", async () => {
    try {
      callStream = await navigator.mediaDevices.getUserMedia({ audio: true });
      ensurePeerConnection();
      setCallUi(true, "In Call (Ready)");
      await sendCallSignal("join", {});
    } catch (err) {
      showInAppToast("Microphone Unavailable", err.message || "Allow microphone permission to join voice call.");
    }
  });

  btnCallMute?.addEventListener("click", () => {
    if (!callStream) return;
    callMuted = !callMuted;
    callStream.getAudioTracks().forEach((t) => { t.enabled = !callMuted; });
    btnCallMute.textContent = callMuted ? "Unmute Mic" : "Mute Mic";
  });

  btnCallHangup?.addEventListener("click", async () => {
    if (callPc) { callPc.close(); callPc = null; }
    if (callStream) { callStream.getTracks().forEach((t) => t.stop()); callStream = null; }
    callMuted = false;
    if (btnCallMute) btnCallMute.textContent = "Mute Mic";
    setCallUi(false, "Idle");
    sendCallSignal("hangup", {}).catch(() => {});
  });

  // Music System (Offline WebAudio Ambient + Local Audio File)
  const musicTrackSelect = document.getElementById("music-track-select");
  const musicFileInput = document.getElementById("music-file-input");
  const btnMusicToggle = document.getElementById("btn-music-toggle");
  const musicVolume = document.getElementById("music-volume");
  const musicStatusPill = document.getElementById("music-status-pill");
  let musicPlaying = false;
  let musicCtx = null;
  let musicGain = null;
  let musicNodes = [];
  let localAudioEl = null;

  function stopMusicPlayback() {
    musicNodes.forEach((n) => { try { n.stop?.(); n.disconnect?.(); } catch (_) {} });
    musicNodes = [];
    if (localAudioEl) { localAudioEl.pause(); }
    musicPlaying = false;
    if (btnMusicToggle) btnMusicToggle.textContent = "Play Music";
    if (musicStatusPill) {
      musicStatusPill.textContent = "Paused";
      musicStatusPill.className = "emu-badge";
    }
  }

  function startAmbientSynth(preset) {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    if (!musicCtx) musicCtx = new AudioCtx();
    if (musicCtx.state === "suspended") musicCtx.resume().catch(() => {});

    musicGain = musicCtx.createGain();
    musicGain.gain.value = (Number(musicVolume?.value ?? 45) / 100) * 0.14;
    musicGain.connect(musicCtx.destination);

    const presets = {
      obsidian_lofi: [130.81, 164.81, 196.0, 246.94],
      cathedral_drone: [110.0, 164.81, 220.0, 329.63],
      cyber_pulse: [146.83, 220.0, 261.63, 329.63],
      emerald_pad: [174.61, 220.0, 261.63, 349.23],
    };
    const freqs = presets[preset] || presets.obsidian_lofi;
    freqs.forEach((f, idx) => {
      const osc = musicCtx.createOscillator();
      osc.type = idx % 2 === 0 ? "sine" : "triangle";
      osc.frequency.value = f;
      osc.connect(musicGain);
      osc.start();
      musicNodes.push(osc);
    });
    musicPlaying = true;
    if (btnMusicToggle) btnMusicToggle.textContent = "Pause Music";
    if (musicStatusPill) {
      musicStatusPill.textContent = "Playing";
      musicStatusPill.className = "emu-badge emu-gse";
    }
  }

  musicTrackSelect?.addEventListener("change", () => {
    if (musicTrackSelect.value === "local_file") {
      musicFileInput?.click();
    } else if (musicPlaying) {
      stopMusicPlayback();
      startAmbientSynth(musicTrackSelect.value);
    }
  });

  musicFileInput?.addEventListener("change", () => {
    const file = musicFileInput.files?.[0];
    if (!file) return;
    stopMusicPlayback();
    if (!localAudioEl) {
      localAudioEl = new Audio();
      localAudioEl.loop = true;
    }
    localAudioEl.src = URL.createObjectURL(file);
    localAudioEl.volume = Number(musicVolume?.value ?? 45) / 100;
    localAudioEl.play().then(() => {
      musicPlaying = true;
      if (btnMusicToggle) btnMusicToggle.textContent = "Pause Music";
      if (musicStatusPill) {
        musicStatusPill.textContent = "Local Audio";
        musicStatusPill.className = "emu-badge emu-gse";
      }
    }).catch(() => {});
  });

  btnMusicToggle?.addEventListener("click", () => {
    if (musicPlaying) {
      stopMusicPlayback();
      return;
    }
    const choice = musicTrackSelect?.value || "obsidian_lofi";
    if (choice === "local_file" && localAudioEl && localAudioEl.src) {
      localAudioEl.volume = Number(musicVolume?.value ?? 45) / 100;
      localAudioEl.play().catch(() => {});
      musicPlaying = true;
      btnMusicToggle.textContent = "Pause Music";
      if (musicStatusPill) { musicStatusPill.textContent = "Local Audio"; musicStatusPill.className = "emu-badge emu-gse"; }
    } else if (choice === "local_file") {
      musicFileInput?.click();
    } else {
      startAmbientSynth(choice);
    }
  });

  musicVolume?.addEventListener("input", () => {
    const v = Number(musicVolume.value) / 100;
    if (musicGain && musicCtx) musicGain.gain.setValueAtTime(v * 0.14, musicCtx.currentTime);
    if (localAudioEl) localAudioEl.volume = v;
  });

  // Initial load + SSE live updates
  refreshAll();
  connectEventStream();
})();
