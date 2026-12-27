// 一节课的播放和跟着走：一讲可以由多段录音组成，按整讲时间统一跳转、连续播放，页面底下是一条整讲的播放条；
// 播放时标出老师正在说的这一句和正在讲的那一节；地址带 ?t=毫秒 时打开就到那一句（跨讲的联系用它跳转）；渲染公式。
// 录音不在原来的位置时，点时间照样滚到那一句。
(() => {
  const player = document.getElementById("player");
  const dataTag = document.getElementById("parts-data");
  const parts = dataTag ? JSON.parse(dataTag.textContent) : [];
  const lines = Array.from(document.querySelectorAll("#transcript .ln"));
  const track = document.getElementById("player-track");
  const vttBase = player && player.dataset ? (player.dataset.vttBase || "") : "";
  let partIndex = 0;
  let current = null;
  let pending = null; // 等文件加载完才能定位时的目标（整讲时间）：加载完之前按它显示，换节时不闪回这一节的开头
  let still = 0; // 没有录音可放时，现在停在哪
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
    if (!player || !parts.length) {
      still = ms; // 没有录音可放：只把听写和时间轴移过去
      return;
    }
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

  // 跳到一个时间，听写和时间轴马上跟过去，不等录音文件加载
  const jump = (ms, play) => {
    seek(ms, play);
    highlight(ms, true);
    showProgress(ms);
  };

  // 点时间就从那里放；data-still 的只移过去不放；data-hear 是「听原话」小窗的，不归这里管
  document.addEventListener("click", (event) => {
    const target = event.target.closest("[data-t]");
    if (!target || target.dataset.hear || !document.querySelector(".lesson")) return;
    if (target.matches(".ln") && !document.querySelector(".lines.can-play")) return; // 录音不在，点一句没有东西可放
    if (target.matches(".ln") && String(getSelection())) return; // 正在选字
    event.preventDefault();
    jump(Number(target.dataset.t), !("still" in target.dataset));
  });

  // 听写可以用 Tab 聚焦，按 Enter 跳到对应时间；空格保留给全局的播放/暂停（和页面提示一致）
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    const line = event.target.closest("#transcript .ln");
    if (!line) return;
    event.preventDefault();
    jump(Number(line.dataset.t), true);
  });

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

  // moved：用户点了某个时间，不管开没开「跟着走」都要把那一句滚出来
  const highlight = (ms, moved) => {
    const line = lineAt(ms);
    if (moved && line) line.hidden = false; // 正在搜索时，跳到的那一句也要看得见
    if (line === current && !moved) return;
    current?.classList.remove("on");
    line?.classList.add("on");
    current = line;
    const follow = document.getElementById("follow-playback");
    if (line && !line.hidden && line.offsetParent !== null && (moved || !follow || follow.checked)) {
      const box = document.getElementById("main"); // 老师的话和笔记一样，跟着整页滚
      const away = line.getBoundingClientRect().top - box.getBoundingClientRect().top - box.clientHeight / 3;
      if (moved || Math.abs(away) > line.offsetHeight) box.scrollBy({ top: away, behavior: moved || Math.abs(away) > 2 * box.clientHeight ? "auto" : "smooth" });
    }
  };

  // 正放着录音换到老师的话：直接到现在说的这一句
  document.addEventListener("lec:shown", () => {
    const follow = document.getElementById("follow-playback");
    if (player && !player.paused && follow?.checked) highlight(position(), true);
  });

  // 播放条：放到哪、正在讲哪一节；点哪里就从哪里放
  const timeline = document.getElementById("timeline");
  const total = timeline ? Number(timeline.dataset.total) : 0;
  const head = timeline?.querySelector(".head");
  const done = timeline?.querySelector(".done");
  const clock = document.getElementById("clock");
  const cards = Array.from(document.querySelectorAll(".part[data-start]"));
  let playingKp = null;

  const showProgress = (ms) => {
    if (total && head) {
      const at = Math.min(total, Math.max(0, ms));
      head.style.left = done.style.width = (100 * at) / total + "%";
      clock.textContent = formatMs(at);
      timeline.setAttribute("aria-valuenow", String(Math.round(at)));
      timeline.setAttribute("aria-valuetext", formatMs(at));
    }
    // 正在讲的知识点：笔记和时间轴上的色块一起标出
    const card = cards.find((c) => Number(c.dataset.start) <= ms && ms < Number(c.dataset.end)) || null;
    const kp = card ? card.dataset.kp : null;
    if (kp === playingKp) return;
    playingKp = kp;
    document.querySelectorAll(".part.is-playing").forEach((el) => el.classList.remove("is-playing"));
    document.querySelectorAll(".band.at").forEach((el) => el.classList.remove("at"));
    if (kp === null) return;
    card.classList.add("is-playing");
    timeline?.querySelector(`.band[data-kp="${kp}"]`)?.classList.add("at");
  };

  if (timeline && total) {
    timeline.addEventListener("click", (event) => {
      const rect = timeline.getBoundingClientRect();
      const ms = Math.round(((event.clientX - rect.left) / rect.width) * total);
      jump(Math.max(0, Math.min(total, ms)), true);
    });
  }

  // 当前播放位置（整讲时间）
  const position = () => (player && parts.length ? pending ?? parts[partIndex].offset + player.currentTime * 1000 : still);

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
    player.addEventListener("error", () => window.lec?.toast("放不出来，录音可能被挪走了"));
  }

  // 与 timecode.format_ms 一致：不到一小时 mm:ss，否则 h:mm:ss
  const formatMs = (ms) => {
    const seconds = Math.max(0, Math.floor(ms / 1000));
    const pad = (n) => String(n).padStart(2, "0");
    const rest = `${pad(Math.floor((seconds % 3600) / 60))}:${pad(seconds % 60)}`;
    return seconds >= 3600 ? `${Math.floor(seconds / 3600)}:${rest}` : rest;
  };

  // 打开时就停在 ?t= 指的地方，不自动放
  const start = new URLSearchParams(location.search).get("t");
  if (start !== null && /^\d{1,9}$/.test(start) && document.querySelector(".lesson")) {
    document.dispatchEvent(new CustomEvent("lec:view", { detail: "said" }));
    jump(Number(start), false);
  }

  // 倍速和快捷键（空格 播放暂停、←/→ 退进 5 秒、[ ] 调速）；在输入框里、开着弹窗时不抢键
  const RATES = [0.75, 1, 1.25, 1.5, 1.75, 2];
  const rateNow = document.querySelector("[data-rate-now]");
  const setRate = (value) => {
    if (!player) return;
    const chosen = RATES.reduce((prev, cur) => (Math.abs(cur - value) < Math.abs(prev - value) ? cur : prev), 1);
    // 换节时浏览器会把倍速重置为 defaultPlaybackRate，两个一起设才能保持
    player.defaultPlaybackRate = chosen;
    player.playbackRate = chosen;
    if (rateNow) rateNow.textContent = chosen + " 倍";
    document.querySelectorAll("[data-rate]").forEach((button) => button.setAttribute("aria-pressed", String(Number(button.dataset.rate) === chosen)));
  };
  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-rate]");
    if (button) setRate(Number(button.dataset.rate));
  });

  const toggle = () => (player.paused ? player.play().catch(() => {}) : player.pause());

  if (document.getElementById("player-bar")) {
    document.addEventListener("keydown", (event) => {
      if (event.defaultPrevented) return;
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      if (document.querySelector("dialog[open]")) return;
      const target = event.target;
      if (target && target.closest && target.closest("input, textarea, select, audio, video, [contenteditable='true']")) return;
      if (event.code === "Space" || event.key === " ") {
        if (!player || !parts.length) return;
        if (target && target.closest && target.closest("button, a, summary")) return;
        event.preventDefault();
        toggle();
        return;
      }
      if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
        event.preventDefault();
        const next = Math.max(0, position() + (event.key === "ArrowLeft" ? -5000 : 5000));
        const ms = total ? Math.min(total, next) : next;
        seek(ms, Boolean(player) && !player.paused);
        highlight(ms);
        showProgress(ms);
        return;
      }
      if (player && (event.key === "[" || event.key === "]")) {
        event.preventDefault();
        const idx = RATES.indexOf(RATES.reduce((p, c) => (Math.abs(c - player.playbackRate) < Math.abs(p - player.playbackRate) ? c : p), 1));
        const next = Math.max(0, Math.min(RATES.length - 1, idx + (event.key === "]" ? 1 : -1)));
        setRate(RATES[next]);
      }
    });
  }

  // 在老师的话里找，和「只看重点句」一起起作用（保留当前句的标记，点中照样跳转）
  const filterInput = document.getElementById("transcript-filter");
  const filterCount = document.getElementById("transcript-filter-count");
  const markedOnly = document.getElementById("marked-only");
  if (filterInput && lines.length) {
    const lineIndex = lines.map((el) => ({ el, text: el.textContent.toLowerCase() }));
    const applyFilter = () => {
      const raw = filterInput.value.trim().toLowerCase();
      const terms = raw ? raw.split(/\s+/) : [];
      const only = Boolean(markedOnly && markedOnly.checked);
      let matched = 0;
      lineIndex.forEach(({ el, text }) => {
        const ok = (!only || el.classList.contains("sig")) && terms.every((term) => text.includes(term));
        el.hidden = !ok;
        if (ok) matched += 1;
      });
      if (filterCount) {
        filterCount.textContent = raw || only ? (matched ? `找到 ${matched} 句` : "没找到，换个词试试") : "";
      }
      document.getElementById("main").scrollTop = 0;
    };
    filterInput.addEventListener("input", applyFilter);
    markedOnly?.addEventListener("change", applyFilter);
  }

  // 底部的播放按钮、静音，和录像的画面
  const playButton = document.getElementById("play");
  if (player && parts.length && playButton) {
    const mute = document.getElementById("mute"); // 在倍速的小菜单里
    const screenBox = document.getElementById("screen");
    const showScreen = document.getElementById("show-screen");
    const sync = () => {
      playButton.classList.toggle("on", !player.paused);
      playButton.setAttribute("aria-label", player.paused ? "播放" : "暂停");
    };
    playButton.addEventListener("click", toggle);
    player.addEventListener("play", sync);
    player.addEventListener("pause", sync);
    mute.addEventListener("click", () => {
      player.muted = !player.muted;
      mute.setAttribute("aria-pressed", player.muted ? "true" : "false");
      mute.textContent = player.muted ? "取消静音" : "静音";
    });
    showScreen?.addEventListener("click", () => {
      screenBox.hidden = !screenBox.hidden;
      showScreen.setAttribute("aria-expanded", screenBox.hidden ? "false" : "true");
      showScreen.textContent = screenBox.hidden ? "看画面" : "收起画面";
      if (!screenBox.hidden) document.dispatchEvent(new CustomEvent("lec:view", { detail: "said" }));
    });
    // 全屏时用浏览器自带的播放条，退出全屏再收起来
    player.addEventListener("click", () => { if (!player.controls) toggle(); });
    document.getElementById("full-screen")?.addEventListener("click", () => player.requestFullscreen().catch(() => {}));
    document.addEventListener("fullscreenchange", () => { player.controls = document.fullscreenElement === player; });
  }

  // KaTeX 已离线内置；自动渲染脚本加载完成后渲染整个 <main>（报告、问答、资料页的 <main> 不是 .page）。
  // 本地加载极快，保留 onload 回调并增加 DOMContentLoaded 幂等兜底，避免 defer 与 onload 时序竞态。
  let mathRendered = false;
  window.renderMath = () => {
    if (mathRendered || !window.renderMathInElement) return;
    const root = document.querySelector("main");
    if (!root) return;
    mathRendered = true;
    window.lec.math(root);
  };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", window.renderMath, { once: true });
  } else {
    window.renderMath();
  }
})();
