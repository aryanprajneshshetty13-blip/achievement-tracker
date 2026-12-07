(() => {
  const token = document.body.dataset.watchToken || "";
  const safeMode = new URLSearchParams(window.location.search).get("safe") === "1";

  const state = {
    selectedAppId: "all",
    status: "unlocked",
    sort: "recent",
    query: "",
    gameFilter: "",
    games: [],
    lastAchData: { items: [], total: 0 },
    showAllSpoilers: false,
    revealedIds: new Set(),
    hideSpoilersForViewers: true,
    unlockChime: "gold_fanfare",
    soundEnabled: false,
  };

  const els = {
    livePill: document.getElementById("watch-live-pill"),
    liveText: document.getElementById("watch-live-text"),
    soundToggle: document.getElementById("watch-sound-toggle"),
    spoilerToggle: document.getElementById("watch-spoiler-toggle"),
    profileHero: document.getElementById("profile-hero"),
    profileBg: document.getElementById("profile-bg-layer"),
    profileDim: document.getElementById("profile-dim-layer"),
    avatarBox: document.getElementById("profile-avatar-box"),
    displayName: document.getElementById("profile-display-name"),
    handleTag: document.getElementById("profile-handle-tag"),
    titleBadge: document.getElementById("profile-title-badge"),
    bioText: document.getElementById("profile-bio-text"),
    statusText: document.getElementById("profile-status-text"),
    pinnedStrip: document.getElementById("pinned-games-strip"),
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
    searchInput: document.getElementById("search-input"),
    sortSelect: document.getElementById("sort-select"),
    resultsSummary: document.getElementById("results-summary"),
    achievementsList: document.getElementById("achievements-list"),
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

  function isSpoilerBlurred(item) {
    if (!item.hidden) return false;
    const key = `${item.app_id}:${item.achievement_id}`;
    if (state.showAllSpoilers || state.revealedIds.has(key)) return false;
    return !item.earned || state.hideSpoilersForViewers;
  }

  function formatEpoch(epoch) {
    if (!epoch || Number(epoch) <= 0) return "Unlocked";
    return new Date(Number(epoch) * 1000).toLocaleString();
  }

  function showToast(title, body) {
    const item = document.createElement("div");
    item.className = "toast-item";
    item.innerHTML = `<div class="toast-title">${escapeHtml(title)}</div><div class="toast-body">${escapeHtml(body)}</div>`;
    els.toastContainer.appendChild(item);
    setTimeout(() => item.remove(), 6000);
  }

  function applyBackgroundStyle(profile) {
    const presets = ["nebula", "ember", "cyber", "abyss", "emerald", "obsidian"];
    presets.forEach((p) => els.profileHero.classList.remove(`preset-${p}`));
    els.profileHero.classList.add(`preset-${profile.background_preset || "nebula"}`);

    els.profileHero.style.setProperty("--profile-accent", profile.accent_color || "#f5b942");
    els.profileHero.style.setProperty("--card-alpha", String((Number(profile.card_opacity ?? 88) / 100).toFixed(2)));

    if (profile.background_path) {
      const mode = profile.background_mode || "cover";
      els.profileBg.style.backgroundImage = `url("${encodeURI(profile.background_path)}")`;
      els.profileBg.style.backgroundSize = mode === "contain" ? "contain" : mode === "tile" ? "auto" : "cover";
      els.profileBg.style.backgroundRepeat = mode === "tile" ? "repeat" : "no-repeat";
      els.profileBg.style.filter = `blur(${Number(profile.background_blur ?? 2)}px)`;
    } else {
      els.profileBg.style.backgroundImage = "none";
      els.profileBg.style.filter = "none";
    }
    const dim = Math.max(0, Math.min(90, Number(profile.background_dim ?? 58))) / 100;
    els.profileDim.style.background = `rgba(7, 10, 18, ${dim.toFixed(2)})`;
  }

  function renderProfile(payload) {
    const profile = payload.profile || {};
    const customUi = payload.custom_ui || {};
    const pinned = payload.pinned_games || [];

    state.hideSpoilersForViewers = profile.hide_spoilers_for_viewers !== false;
    state.unlockChime = profile.unlock_chime || "gold_fanfare";

    els.displayName.textContent = profile.display_name || "Player One";
    els.handleTag.textContent = profile.handle || "";
    els.titleBadge.textContent = profile.title || "Achievement Hunter";
    els.bioText.textContent = profile.bio || "";
    els.statusText.textContent = profile.status_text || "";

    const frames = ["gold", "neon", "emerald", "crimson", "minimal", "none"];
    frames.forEach((f) => els.avatarBox.classList.remove(`frame-${f}`));
    els.avatarBox.classList.add(`frame-${profile.avatar_frame || "gold"}`);
    els.avatarBox.innerHTML = profile.avatar_path
      ? `<img src="${escapeHtml(profile.avatar_path)}" alt="Player avatar">`
      : presetAvatarSvg(profile.avatar_preset || "trophy");

    applyBackgroundStyle(profile);

    els.pinnedStrip.innerHTML = pinned.length
      ? pinned
          .map(
            (g) => `
            <div class="pinned-chip">
              ${g.cover_path ? `<img src="${escapeHtml(g.cover_path)}" alt="${escapeHtml(g.display_name)}">` : ""}
              <div>
                <strong>${escapeHtml(g.display_name)}</strong>
                <span>${g.unlocked_count}/${g.total_count} (${g.completion_pct}%)</span>
              </div>
            </div>`
          )
          .join("")
      : `<span class="muted">No games pinned yet</span>`;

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

  function renderStats(stats) {
    els.statUnlocked.textContent = Number(stats.unlocked_achievements || 0).toLocaleString();
    const rareNote = stats.ultra_rare_unlocked > 0 ? ` · ${stats.ultra_rare_unlocked} ultra rare` : "";
    els.statCompletion.textContent = `${stats.completion_pct || 0}% of ${Number(stats.total_achievements || 0).toLocaleString()} tracked${rareNote}`;
    els.statGames.textContent = Number(stats.total_games || 0).toLocaleString();
    els.statGamesMeta.textContent = `${stats.games_with_achievements || 0} with achievement files`;
    els.statEmulators.innerHTML =
      stats.emulators && stats.emulators.length
        ? stats.emulators
            .map((e) => `<span class="emu-badge">${escapeHtml(e.emulator)}: ${e.unlocked}/${e.total}</span>`)
            .join("")
        : `<span class="muted">No achievements tracked yet</span>`;
    if (stats.latest_unlock_at && stats.latest_unlock_at > 0) {
      els.statLatestTime.textContent = formatEpoch(stats.latest_unlock_at);
      els.statLatestMeta.textContent = "Most recent achievement";
    } else {
      els.statLatestTime.textContent = "—";
      els.statLatestMeta.textContent = "Waiting for unlocks";
    }
  }

  function renderGames() {
    const term = state.gameFilter.trim().toLowerCase();
    const filtered = state.games.filter(
      (g) => !term || g.display_name.toLowerCase().includes(term) || g.app_id.toLowerCase().includes(term)
    );
    els.gamesCountBadge.textContent = String(filtered.length);

    const allCard = `
      <div class="game-item ${state.selectedAppId === "all" ? "active" : ""}" data-app-id="all">
        <div class="game-item-top"><span class="game-title">All Tracked Games</span></div>
        <div class="game-meta-row"><span>${state.games.length} tracked</span><span>Click to filter</span></div>
      </div>`;
    const cards = filtered
      .map(
        (g) => `
        <div class="game-item ${state.selectedAppId === g.app_id ? "active" : ""}" data-app-id="${escapeHtml(g.app_id)}">
          ${g.cover_path ? `<img class="game-cover-thumb" src="${escapeHtml(g.cover_path)}" alt="${escapeHtml(g.display_name)}">` : ""}
          <div class="game-item-top"><span class="game-title">${escapeHtml(g.display_name)}</span></div>
          <div class="game-meta-row"><span>${escapeHtml(g.emulator || "Unknown")}</span><strong>${g.unlocked_count}/${g.total_count}</strong></div>
          <div class="progress-track"><div class="progress-fill" style="width:${g.completion_pct}%"></div></div>
        </div>`
      )
      .join("");
    els.gamesList.innerHTML = allCard + cards;
  }

  function renderAchievements(ach) {
    state.lastAchData = ach || { items: [], total: 0 };
    const items = state.lastAchData.items || [];
    els.resultsSummary.textContent = `Showing ${items.length} of ${Number(state.lastAchData.total || 0).toLocaleString()} achievements`;
    if (!items.length) {
      els.achievementsList.innerHTML = `<div class="empty-state"><p>No matching achievements yet.</p></div>`;
      return;
    }
    const trophy = presetAvatarSvg("trophy");
    els.achievementsList.innerHTML = items
      .map((item) => {
        const achKey = `${item.app_id}:${item.achievement_id}`;
        const blurred = isSpoilerBlurred(item);
        const secretBadge = item.hidden
          ? `<span class="secret-badge">${blurred ? "Secret (Click to Reveal)" : "Secret"}</span>`
          : "";
        return `
        <article class="ach-card ${item.earned ? "earned" : "locked"} ${blurred ? "spoiler-blurred" : ""}" data-ach-key="${escapeHtml(achKey)}">
          <div class="ach-icon" aria-hidden="true">${
            item.icon_path
              ? `<img class="ach-icon-img" src="${escapeHtml(item.icon_path)}" alt="" loading="lazy"><span style="display:none">${trophy}</span>`
              : trophy
          }</div>
          <div class="ach-main">
            <div class="ach-title-row">
              <span class="ach-name ${blurred ? "spoiler-text" : ""}">${escapeHtml(item.display_name || item.achievement_id)}</span>
              ${secretBadge}
              ${rarityBadgeHtml(item)}
            </div>
            ${item.description ? `<p class="ach-desc ${blurred ? "spoiler-text" : ""}">${escapeHtml(item.description)}</p>` : ""}
            <div class="ach-sub">
              <span>${escapeHtml(item.display_game_name)}</span>
              <span class="emu-badge">${escapeHtml(item.emulator)}</span>
              ${blurred ? `<span class="spoiler-hint">Click card to reveal spoiler</span>` : ""}
            </div>
          </div>
          <div class="ach-right">
            ${item.earned ? `<span class="unlock-time">${escapeHtml(formatEpoch(item.unlocked_at))}</span>` : `<span class="locked-label">Locked</span>`}
            ${item.max_progress > 0 ? `<span class="progress-chip">${item.cur_progress} / ${item.max_progress}</span>` : ""}
          </div>
        </article>`;
      })
      .join("");
  }

  async function loadShowcase() {
    const params = new URLSearchParams({
      status: state.status,
      sort: state.sort,
      limit: "400",
    });
    if (state.selectedAppId !== "all") params.set("app_id", state.selectedAppId);
    if (state.query.trim()) params.set("q", state.query.trim());

    const res = await fetch(`/api/watch/${encodeURIComponent(token)}?${params.toString()}`);
    if (!res.ok) {
      els.resultsSummary.textContent = "Watch link expired or invalid.";
      return;
    }
    const data = await res.json();
    state.games = data.games || [];
    renderProfile(data);
    renderStats(data.stats || {});
    renderGames();
    renderAchievements(data.achievements || {});
  }

  function connectWatchStream() {
    if (typeof EventSource === "undefined" || !token) return;
    const source = new EventSource(`/api/watch/${encodeURIComponent(token)}/events`);
    let wasWatcherActive = false;

    source.onmessage = async (event) => {
      try {
        const payload = JSON.parse(event.data);
        if (payload.type === "connected") {
          wasWatcherActive = Boolean(payload.watcher_active);
          els.livePill.classList.toggle("online", wasWatcherActive);
          els.livePill.classList.toggle("offline", !wasWatcherActive);
          els.liveText.textContent = wasWatcherActive ? "Watching Live" : "Showcase Snapshot";
          if (!wasWatcherActive) {
            source.close();
          }
        } else if (payload.type === "unlock") {
          if (state.soundEnabled) {
            playUnlockChime(state.unlockChime);
          }
          const pctNote = payload.rarity_pct !== null && payload.rarity_pct !== undefined
            ? ` [${Number(payload.rarity_pct).toFixed(1)}% Global]`
            : "";
          showToast(`Achievement Unlocked (${payload.emulator})`, `${payload.game_name}: ${payload.display_name}${pctNote}`);
          await loadShowcase();
        } else if (payload.type === "profile_updated" || payload.type === "scan_complete" || payload.type === "metadata_updated") {
          await loadShowcase();
        }
      } catch (_) {}
    };

    source.onerror = () => {
      if (!wasWatcherActive) {
        source.close();
        return;
      }
      els.livePill.classList.remove("online");
      els.livePill.classList.add("offline");
      els.liveText.textContent = "Reconnecting...";
    };
  }

  els.gamesList.addEventListener("click", (e) => {
    const card = e.target.closest(".game-item");
    if (!card) return;
    state.selectedAppId = card.dataset.appId;
    renderGames();
    loadShowcase();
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
      loadShowcase();
    });
  });

  let searchTimer = null;
  els.searchInput.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.query = els.searchInput.value;
      loadShowcase();
    }, 150);
  });

  els.sortSelect.addEventListener("change", () => {
    state.sort = els.sortSelect.value;
    loadShowcase();
  });

  if (els.spoilerToggle) {
    els.spoilerToggle.addEventListener("click", () => {
      state.showAllSpoilers = !state.showAllSpoilers;
      els.spoilerToggle.classList.toggle("active", state.showAllSpoilers);
      els.spoilerToggle.setAttribute("aria-pressed", state.showAllSpoilers ? "true" : "false");
      els.spoilerToggle.textContent = state.showAllSpoilers ? "Hide Secret Spoilers" : "Show Secret Spoilers";
      renderAchievements(state.lastAchData);
    });
  }

  if (els.soundToggle) {
    els.soundToggle.addEventListener("click", () => {
      state.soundEnabled = !state.soundEnabled;
      els.soundToggle.setAttribute("aria-pressed", state.soundEnabled ? "true" : "false");
      els.soundToggle.textContent = state.soundEnabled ? "Chime: On" : "Chime: Off";
      if (state.soundEnabled && state.unlockChime !== "silent") {
        playUnlockChime(state.unlockChime);
      }
    });
  }

  els.achievementsList.addEventListener("click", (e) => {
    const card = e.target.closest(".ach-card.spoiler-blurred");
    if (!card || !card.dataset.achKey) return;
    state.revealedIds.add(card.dataset.achKey);
    renderAchievements(state.lastAchData);
  });

  document.getElementById("btn-watch-refresh").addEventListener("click", loadShowcase);

  document.addEventListener(
    "error",
    (e) => {
      const target = e.target;
      if (target && target.tagName === "IMG") {
        target.style.display = "none";
        if (target.classList.contains("ach-icon-img") && target.nextElementSibling) {
          target.nextElementSibling.style.display = "block";
        }
      }
    },
    true
  );

  loadShowcase();
  connectWatchStream();
})();
