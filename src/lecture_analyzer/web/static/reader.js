// 讲的阅读页：一讲可以由多节音视频组成，按整讲时间统一跳转、连续播放，多节的讲用一条整讲进度条；
// 播放时高亮当前转写句和正在讲的知识点、更新时间轴；地址带 ?t=毫秒 时打开页面即定位到该时间（跨讲的联系用它跳转）；渲染公式
(() => {
  const player = document.getElementById("player");
  const dataTag = document.getElementById("parts-data");
  const parts = dataTag ? JSON.parse(dataTag.textContent) : [];
  const lines = Array.from(document.querySelectorAll(".line[data-t]"));
  const track = document.getElementById("player-track");
  const vttBase = player && player.dataset ? (player.dataset.vttBase || "") : "";
  let partIndex = 0;
  let current = null;
  let pending = null; // 等文件加载完才能定位时的目标（整讲时间）：加载完之前按它显示，换节时不闪回这一节的开头
  let pendingLoad = null; // 上一次未触发的 loadedmetadata 回调，连续跳转时先移除避免互相覆盖

  // 整讲时间落在哪一节：最后一个起点不晚于该时间的节
  const partAt = (ms) => {
    let index = 0;
    parts.forEach((part, i) => { if (part.offset <= ms) index = i; });
    return index;
  };

  let subtitlesOff = false; // 用户是否在原生字幕菜单里主动关掉了字幕
  let autoDisabled = false; // 当前是不是因为切到音频节才临时禁用字幕轨

  // 多节讲切换媒体时同步切换字幕；音频节没有字幕
  const syncTrack = (index) => {
    if (!track || !vttBase || !parts[index]) return;
    const textTrack = track.track;
    if (!parts[index].video) {
      if (!autoDisabled && textTrack && textTrack.mode === "disabled") subtitlesOff = true;
      autoDisabled = true;
      if (textTrack) textTrack.mode = "disabled";
      track.setAttribute("hidden", "");
      track.removeAttribute("src");
      return;
    }
    if (!autoDisabled && textTrack) {
      if (textTrack.mode === "disabled") subtitlesOff = true;
      else if (textTrack.mode === "showing") subtitlesOff = false;
    }
    autoDisabled = false;
    track.removeAttribute("hidden");
    if (textTrack) textTrack.mode = "hidden"; // 先启用再改 src，Chromium 才会重新加载字幕
    track.src = vttBase + "?part=" + (index + 1);
    if (textTrack) textTrack.mode = subtitlesOff ? "disabled" : "showing";
  };

  const loadPart = (index) => {
    partIndex = index;
    player.src = parts[index].src;
    syncTrack(index);
  };

  if (parts.length) syncTrack(0);

  const seek = (ms, play) => {
    if (!player || !parts.length) return;
    if (pendingLoad) {
      player.removeEventListener("loadedmetadata", pendingLoad);
      pendingLoad = null;
    }
    const index = partAt(ms);
    const go = () => {
      pendingLoad = null;
      player.currentTime = Math.max(0, (ms - parts[index].offset) / 1000);
      pending = null;
      if (play) player.play().catch(() => {}); // 浏览器禁止自动播放时，至少已跳到对应位置
    };
    if (index === partIndex && player.readyState >= 1) {
      go();
      return;
    }
    // 要等这一节的文件加载完才能定位
    pending = ms;
    pendingLoad = go;
    if (index !== partIndex) loadPart(index);
    player.addEventListener("loadedmetadata", go, { once: true });
  };

  document.addEventListener("click", (event) => {
    const target = event.target.closest("[data-t]");
    if (!target || !player) return;
    event.preventDefault();
    seek(Number(target.dataset.t), true);
  });

  // 转写句可以用 Tab 聚焦，按 Enter 跳到对应时间；空格保留给全局的播放/暂停（和页面提示一致）
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    const line = event.target.closest(".line[data-t]");
    if (!line || !player) return;
    event.preventDefault();
    seek(Number(line.dataset.t), true);
  });

  // 播放器折叠状态记在本机；无脚本时 <details> 默认展开，页面照常可用
  const playerDetails = document.getElementById("player-details");
  if (playerDetails) {
    playerDetails.addEventListener("toggle", () => {
      try {
        window.localStorage.setItem("lec_player_collapsed", playerDetails.open ? "0" : "1");
      } catch (error) {}
    });
  }

  // 找到最后一句开始时间不晚于当前播放位置的转写句
  const lineAt = (ms) => {
    let low = 0;
    let high = lines.length - 1;
    let found = null;
    while (low <= high) {
      const mid = (low + high) >> 1;
      if (Number(lines[mid].dataset.t) <= ms) {
        found = lines[mid];
        low = mid + 1;
      } else {
        high = mid - 1;
      }
    }
    return found;
  };

  const highlight = (ms) => {
    const line = lineAt(ms);
    if (line === current) return;
    current?.classList.remove("is-current");
    line?.classList.add("is-current");
    current = line;
    // 右栏的转写：开着「跟随播放」、转写页签可见且当前句未被过滤隐藏时，把当前句滚到上三分之一处
    const box = line?.closest(".lines");
    const follow = document.getElementById("follow-playback");
    if (line && !line.hidden && box && box.offsetParent !== null && (!follow || follow.checked)) {
      box.scrollTo({ top: line.offsetTop - box.clientHeight / 3, behavior: "smooth" });
    }
  };

  // 时间轴（右栏播放器下方）：播放位置、当前知识点的色条；点击跳到对应时间
  const timeline = document.getElementById("timeline");
  const total = timeline ? Number(timeline.dataset.total) : 0;
  const fill = timeline?.querySelector(".tl-fill");
  const head = timeline?.querySelector(".tl-head");
  const kpCards = Array.from(document.querySelectorAll(".kp-card[data-start]"));
  let playingKp = null;

  const showProgress = (ms) => {
    if (total && fill && head) {
      const percent = Math.min(100, Math.max(0, (100 * ms) / total));
      fill.style.width = percent + "%";
      head.style.left = percent + "%";
    }
    // 正在播放的知识点：笔记卡片、侧栏目录和时间轴上的色条一起标出
    const card = kpCards.find((c) => Number(c.dataset.start) <= ms && ms < Number(c.dataset.end)) || null;
    const kp = card ? card.dataset.kp : null;
    if (kp === playingKp) return;
    playingKp = kp;
    document.querySelectorAll(".kp-card.is-playing, .side-sub.is-playing, .tl-band.is-on").forEach((el) => {
      el.classList.remove("is-playing", "is-on");
    });
    if (kp === null) return;
    card.classList.add("is-playing");
    document.querySelector(`.side-sub[data-kp="${kp}"]`)?.classList.add("is-playing");
    document.querySelector(`.tl-band[data-kp="${kp}"]`)?.classList.add("is-on");
  };

  if (timeline && total) {
    timeline.addEventListener("click", (event) => {
      const rect = timeline.getBoundingClientRect();
      const ms = Math.round(((event.clientX - rect.left) / rect.width) * total);
      seek(Math.max(0, Math.min(total, ms)), true);
      showProgress(ms);
    });
  }

  // 当前播放位置（整讲时间）
  const position = () => pending ?? parts[partIndex].offset + player.currentTime * 1000;

  if (player && parts.length) {
    player.addEventListener("timeupdate", () => {
      const ms = position();
      if (lines.length) highlight(ms);
      showProgress(ms);
    });
    // 一节放完自动接着放下一节
    player.addEventListener("ended", () => {
      if (partIndex + 1 >= parts.length) return;
      loadPart(partIndex + 1);
      player.play().catch(() => {});
    });
    const start = new URLSearchParams(location.search).get("t");
    if (start !== null && /^\d+$/.test(start)) {
      seek(Number(start), false);
      highlight(Number(start));
      showProgress(Number(start));
    }
  }

  // 与 timecode.format_ms 一致：不到一小时 mm:ss，否则 h:mm:ss
  const formatMs = (ms) => {
    const seconds = Math.max(0, Math.floor(ms / 1000));
    const pad = (n) => String(n).padStart(2, "0");
    const rest = `${pad(Math.floor((seconds % 3600) / 60))}:${pad(seconds % 60)}`;
    return seconds >= 3600 ? `${Math.floor(seconds / 3600)}:${rest}` : rest;
  };

  // 统一倍速控制与焦点安全快捷键（单节/多节讲共用：Space 播放暂停、←/→ ±5s、[/] 调速）
  const RATES = [0.75, 1, 1.25, 1.5, 1.75, 2];
  const speedButtons = Array.from(document.querySelectorAll("#player-speed-bar [data-rate]"));
  const rateSelect = document.querySelector("#player-controls .pc-rate");
  const totalDurationMs = () => {
    if (total > 0) return total;
    if (!parts.length) return 0;
    const last = parts[parts.length - 1];
    if (last.duration) return last.offset + last.duration;
    return Number.isFinite(player?.duration) ? last.offset + player.duration * 1000 : 0;
  };
  const setRate = (value) => {
    if (!player) return;
    const chosen = RATES.reduce((prev, cur) => (Math.abs(cur - value) < Math.abs(prev - value) ? cur : prev), 1);
    // 换节时浏览器会把倍速重置为 defaultPlaybackRate，两个一起设才能保持
    player.defaultPlaybackRate = chosen;
    player.playbackRate = chosen;
    speedButtons.forEach((btn) => {
      btn.setAttribute("aria-pressed", Number(btn.dataset.rate) === chosen ? "true" : "false");
    });
    if (rateSelect) rateSelect.value = String(chosen);
  };
  speedButtons.forEach((btn) => {
    btn.addEventListener("click", () => setRate(Number(btn.dataset.rate)));
  });

  if (player && parts.length) {
    document.addEventListener("keydown", (event) => {
      if (event.defaultPrevented) return;
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      const target = event.target;
      if (target && target.closest && target.closest("input, textarea, select, [contenteditable='true']")) return;
      if (event.code === "Space" || event.key === " ") {
        if (target && target.closest && target.closest("button, a, summary")) return;
        event.preventDefault();
        if (player.paused) player.play().catch(() => {});
        else player.pause();
        return;
      }
      if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
        event.preventDefault();
        const delta = event.key === "ArrowLeft" ? -5000 : 5000;
        const maxMs = totalDurationMs();
        const nextMs = Math.max(0, maxMs ? Math.min(maxMs, position() + delta) : position() + delta);
        seek(nextMs, !player.paused);
        showProgress(nextMs);
        return;
      }
      if (event.key === "[" || event.key === "]") {
        event.preventDefault();
        const idx = RATES.indexOf(RATES.reduce((p, c) => (Math.abs(c - player.playbackRate) < Math.abs(p - player.playbackRate) ? c : p), 1));
        const next = Math.max(0, Math.min(RATES.length - 1, idx + (event.key === "]" ? 1 : -1)));
        setRate(RATES[next]);
      }
    });
  }

  // 右栏转写实时关键字过滤（保留当前句高亮与点中跳转）
  const filterInput = document.getElementById("transcript-filter");
  const filterCount = document.getElementById("transcript-filter-count");
  const filterClear = document.getElementById("transcript-filter-clear");
  if (filterInput && lines.length) {
    const lineIndex = lines.map((el) => ({ el, text: el.textContent.toLowerCase() }));
    const applyFilter = () => {
      const raw = filterInput.value.trim().toLowerCase();
      const terms = raw ? raw.split(/\s+/) : [];
      let matched = 0;
      lineIndex.forEach(({ el, text }) => {
        const ok = !terms.length || terms.every((term) => text.includes(term));
        el.hidden = !ok;
        if (ok) matched += 1;
      });
      if (filterClear) filterClear.hidden = !raw;
      if (filterCount) {
        filterCount.textContent = raw ? (matched ? `命中 ${matched}/${lines.length} 句` : "没有匹配的转写") : "";
      }
    };
    filterInput.addEventListener("input", applyFilter);
    filterClear?.addEventListener("click", () => {
      filterInput.value = "";
      applyFilter();
      filterInput.focus();
    });
  }

  // 多节的讲：整讲一条进度条、整讲时间，换节由脚本完成（M4 验收：原生控件只显示当前这一节，像被分成了几段）
  const controls = document.getElementById("player-controls");
  if (player && controls && parts.length > 1) {
    const playButton = controls.querySelector(".pc-play");
    const now = controls.querySelector(".pc-now");
    const bar = controls.querySelector(".pc-seek");
    const rate = controls.querySelector(".pc-rate");
    const mute = controls.querySelector(".pc-mute");
    const full = controls.querySelector(".pc-full");
    let dragging = false;
    const toggle = () => (player.paused ? player.play().catch(() => {}) : player.pause());
    const show = () => {
      const ms = position();
      now.textContent = formatMs(ms);
      if (!dragging) bar.value = ms;
    };

    player.controls = false;
    controls.hidden = false;
    player.addEventListener("click", toggle);
    playButton.addEventListener("click", toggle);
    player.addEventListener("play", () => { playButton.textContent = "暂停"; });
    player.addEventListener("pause", () => { playButton.textContent = "播放"; });
    player.addEventListener("timeupdate", show);
    // 拖动时只预览时间，松开后再跳转（跨节时换文件）
    bar.addEventListener("input", () => {
      dragging = true;
      now.textContent = formatMs(Number(bar.value));
    });
    bar.addEventListener("change", () => {
      dragging = false;
      seek(Number(bar.value), !player.paused);
      show();
    });
    rate.addEventListener("change", () => setRate(Number(rate.value)));
    mute.addEventListener("click", () => {
      player.muted = !player.muted;
      mute.textContent = player.muted ? "取消静音" : "静音";
    });
    if (full) {
      const frame = controls.closest(".player-frame");
      full.addEventListener("click", () => {
        (document.fullscreenElement ? document.exitFullscreen() : frame.requestFullscreen()).catch(() => {});
      });
      document.addEventListener("fullscreenchange", () => {
        full.textContent = document.fullscreenElement ? "退出全屏" : "全屏";
      });
    }
    show();
  }

  // KaTeX 已离线内置；自动渲染脚本加载完成后渲染整个 <main>（报告、问答、资料页的 <main> 不是 .page）。
  // 本地加载极快，保留 onload 回调并增加 DOMContentLoaded 幂等兜底，避免 defer 与 onload 时序竞态。
  let mathRendered = false;
  window.renderMath = () => {
    if (mathRendered || !window.renderMathInElement) return;
    const root = document.querySelector("main");
    if (!root) return;
    mathRendered = true;
    window.renderMathInElement(root, {
      delimiters: [
        { left: "$$", right: "$$", display: true },
        { left: "$", right: "$", display: false },
      ],
      throwOnError: false,
    });
  };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", window.renderMath, { once: true });
  } else {
    window.renderMath();
  }
})();
