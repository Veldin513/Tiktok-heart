"use strict";

// Keep the newest chunk and a sliding window of three chunks. Cursors are
// validated by the reader, so rotation cannot splice two files together.
const eventScroll = (() => {
  const threshold = 75;
  let stream = null;
  let top = 0;
  let position = null;
  const el = document.getElementById("logs");
  const browsing = () => Boolean(stream && (stream.loading || stream.index || stream.parts.length > 1));
  const active = () => state.activeView === "logs" && !$("#log-events").hidden;

  function begin(query, data, request) {
    el.removeAttribute("aria-busy");
    stream = {query, head: data, parts: [data], index: 0, cursors: [""], loading: false};
    eventSnapshot = data;
    updateLogSource(data);
    filterEventPage();
    if (request != null) {
      journal.readSucceeded(data);
      journal.watch(request, data);
    }
  }

  const distanceToEdge = bottom => bottom ? el.scrollHeight - el.clientHeight - el.scrollTop : el.scrollTop;

  function updateJumpButton() {
    const bottom = state.logSource === "worker_stdout";
    const jump = $("#log-jump");
    const history = browsing();
    jump.hidden = !stream || (!history && distanceToEdge(bottom) < 50);
    if (!jump.hidden) jump.textContent = history ? "К последним" : bottom ? "Вниз" : "Наверх";
  }

  function sync() {
    remember();
    updateJumpButton();
    const fallback = $("#log-extend");
    fallback.hidden = !stream || !stream.parts.at(-1).older || el.scrollHeight > el.clientHeight + 1;
    fallback.disabled = Boolean(stream?.loading);
  }

  function remember() {
    top = el.scrollTop;
    const row = firstVisibleLogRow(el, el.children);
    position = null;
    if (!row?.logItem || !el.clientHeight) return;
    const rect = row.getBoundingClientRect();
    position = {
      row, width: el.clientWidth, height: el.clientHeight,
      bottom: top > 0 && distanceToEdge(true) < 2,
      fraction: Math.max(0, el.getBoundingClientRect().top - rect.top) / rect.height,
    };
  }

  function reflow() {
    if (!active() || !stream) return;
    if (position?.row.parentElement === el) {
      const {row, fraction, bottom} = position;
      const rect = row.getBoundingClientRect();
      const shift = rect.top + fraction * rect.height - el.getBoundingClientRect().top;
      el.scrollTop = bottom ? el.scrollHeight : top ? el.scrollTop + shift / (el.currentCSSZoom || 1) : 0;
    }
    // The resulting scroll event is a layout adjustment, not a page request.
    sync();
  }

  function combined(s) {
    const lines = [];
    const raw = s.parts.some(part => part.raw_lines) ? [] : undefined;
    const counts = {};
    for (let i = s.parts.length - 1; i >= 0; --i) {
      const part = s.parts[i];
      if (raw) {
        const offset = raw.length;
        for (const [index, row] of part.lines.entries()) {
          lines.push({...row, raw_index: offset + (row.raw_index ?? index)});
        }
        for (const row of part.raw_lines ?? part.lines) raw.push(row);
      } else {
        for (const row of part.lines) lines.push(row);
      }
      for (const [mode, count] of Object.entries(part.counts || {})) counts[mode] = (counts[mode] || 0) + count;
    }
    return {...s.head, lines, raw_lines: raw, counts, shown: lines.length, total: lines.length,
      older: s.parts.at(-1).older, truncated: s.parts.some(part => part.truncated), reset: false};
  }

  async function extend(older) {
    const s = stream;
    if (!active() || !s || s.loading) return;
    const cursor = older ? s.parts.at(-1).older : s.cursors[s.index - 1];
    if (older ? !cursor : !s.index) return;
    const towardsBottom = older === (state.logSource !== "worker_stdout");
    const start = el.scrollTop;
    s.loading = true;
    journal.stopWatch();
    const request = ++state.logRequest;
    const accepted = () => active() && stream === s && request === state.logRequest;
    el.setAttribute("aria-busy", "true");
    $("#log-extend").disabled = true;
    try {
      const data = cursor ? await api("/api/logs?" + s.query + "&before=" + encodeURIComponent(cursor)) : s.head;
      if (!accepted()) return;
      if (data.name !== s.head.name || data.profile_key !== s.head.profile_key || data.filter !== "all") {
        throw new Error("Источник журнала изменился.");
      }
      journal.clearIssue();
      if (data.reset) {
        begin(s.query, data, request);
        toEdge();
        return;
      }
      // A slow read must not evict the rows the reader has returned to.
      if ((el.scrollTop - start) * (towardsBottom ? 1 : -1) < -threshold) return;
      if (older) {
        if (data.older === cursor) throw new Error("Не удалось прочитать предыдущие записи.");
        s.cursors[s.index + s.parts.length] = cursor;
        s.parts.push(data);
        if (s.parts.length > 3) { s.parts.shift(); s.index++; }
      } else {
        s.parts.unshift(data);
        s.index--;
        if (s.parts.length > 3) s.parts.pop();
      }
      eventSnapshot = combined(s);
      filterEventPage(true);
    } catch (error) {
      if (!accepted()) return;
      if (!(error instanceof ConnectionError)) {
        eventReadFailed(error);
        return;
      }
      $("#event-notice").textContent = "Нет связи. Прокрутите ещё раз или обновите журнал.";
      $("#event-notice").hidden = false;
    } finally {
      s.loading = false;
      if (stream === s) {
        el.removeAttribute("aria-busy");
        sync();
        updateEventMode();
        if (accepted() && !browsing()) journal.watch(request, s.head);
      }
    }
  }

  function toEdge() {
    el.scrollTop = state.logSource === "worker_stdout" ? el.scrollHeight : 0;
    sync();
  }

  function latest(explicit = false) {
    if (!stream) return;
    const {head, query} = stream;
    begin(query, head);

    toEdge();
    // Returning by scrolling or by shortcut also catches lines appended
    // while the snapshot was being read. Respect an explicit pause.
    if (!eventViewPaused() && (explicit || state.autoRefresh)) loadLogs();
  }

  function approach(direction) {
    const s = stream;
    if (!s || s.loading || !active() || !direction) return;
    const normal = state.logSource !== "worker_stdout";
    const older = normal === (direction > 0);
    const remaining = distanceToEdge(direction > 0);
    if (remaining > threshold) return;
    if (!older && !s.index) {
      if (browsing() && remaining <= 1) latest();
    } else if (!older || s.parts.at(-1).older) {
      extend(older);
      return true;
    }
  }

  function bind() {
    el.addEventListener("log-reflow", reflow);
    el.addEventListener("scroll", () => {
      // A smaller scroll range can clamp scrollTop before ResizeObserver runs.
      if (position && (position.width !== el.clientWidth || position.height !== el.clientHeight)) return;
      const delta = el.scrollTop - top;
      if (delta) remember();
      updateJumpButton();
      approach(delta);
    }, {passive: true});
    // With few matches, a collapsed group, or an unusually large entry
    // there may be no scrollbar. Wheel and keyboard still work at the edge.
    el.addEventListener("wheel", event => {
      if (event.ctrlKey || !event.deltaY) return;
      if (distanceToEdge(event.deltaY > 0) <= 1 && approach(event.deltaY)) event.preventDefault();
    }, {passive: false});
    el.addEventListener("keydown", event => {
      if (event.target !== el || event.ctrlKey || event.altKey || event.metaKey) return;
      const direction = {PageUp: -1, ArrowUp: -1, PageDown: 1, ArrowDown: 1}[event.key];
      if (direction && approach(direction)) event.preventDefault();
    });
    $("#log-extend").onclick = () => { el.focus({preventScroll: true}); extend(true); };
    $("#log-jump").onclick = () => {
      if (browsing()) latest(true);
      else toEdge();
      el.focus({preventScroll: true});
    };
  }
  function clear() {
    stream = null;
    position = null;
    el.removeAttribute("aria-busy");
    $("#log-extend").hidden = true;
    $("#log-jump").hidden = true;
  }
  return {begin, clear, bind, sync, browsing};
})();
