"use strict";

const {journalRows, renderLogLines, firstVisibleLogRow, workerEvent, highlightMatches, searchPattern} = (() => {
  const levels = {info: "Инфо", warning: "Внимание", error: "Ошибка", success: "Успех", debug: "Отладка"};
  const header = /^(\d{2}\.\d{2}\.\d{4}|\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2}(?:[.,]\d{1,6})?)\s+\[(\w+)\]\s+(.+)$/;
  const views = new WeakMap();

  const trace = /^#([\da-f]{8}) · (.+)$/i;

  function parseLine(line, technical, query) {
    const match = header.exec(line.text);
    if (!match) return line;
    const [, stamp, time, level, detail] = match;
    // Keep literal traceback lines and old, unstructured console output intact.
    const run = technical && trace.exec(detail);
    if (technical && !run && !line.converted) return line;
    const date = stamp.includes("-") ? stamp.split("-").reverse().join(".") : stamp;
    const message = (run ? run[2] : detail).replace(/^(\[[^\]]+\] )?✅\s*/, "$1");
    // A hit in a hidden prefix, severity or date still needs to be visible.
    if (query && !message.toLowerCase().includes(query) && !time.includes(query)) return line;
    const [h, m, s] = time.replace(",", ".").split(":").map(Number);
    return {...line, date, time, seconds: h * 3600 + m * 60 + s, message, level, run: run?.[1]};
  }

  function journalRows(lines, raw, search, technical = false) {
    const ordered = technical ? lines : [...lines].reverse();
    if (raw) return ordered;
    const query = search?.toLowerCase() || "";
    const rows = [];
    for (const line of ordered) {
      const item = parseLine(line, technical, query);
      const last = rows.at(-1);
      if (!query && !technical && item.message && last?.message === item.message &&
          last.kind === item.kind && last.level === item.level && last.date === item.date &&
          item.seconds <= last.seconds && last.seconds - item.seconds <= 60) {
        (last.repeats ??= []).push(item);
      } else {
        rows.push(item);
      }
    }
    return rows;
  }

  function prepareRows(groups, expanded) {
    const rows = [];
    const occurrences = new Map();
    const retained = new Set();
    for (const group of groups) {
      if (!group.repeats) {
        rows.push(group);
        continue;
      }
      // Either end can disappear when a page slides. Match the lines still
      // present and distinguish identical bursts in the same second.
      const keys = [group, ...group.repeats].map(({text}) => {
        const ordinal = occurrences.get(text) || 0;
        occurrences.set(text, ordinal + 1);
        return ordinal + ":" + text;
      });
      const open = keys.some(key => expanded.has(key));
      rows.push({...group, keys, open, firstTime: group.repeats.at(-1).time, count: keys.length});
      if (open) {
        for (const key of keys) retained.add(key);
        rows.push(...group.repeats);
      }
    }
    return {rows, retained};
  }

  function element(tag, name, text) {
    const node = document.createElement(tag);
    node.className = name;
    if (text) node.textContent = text;
    return node;
  }

  function searchPattern(query) {
    return query ? new RegExp(query.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "giu") : null;
  }

  function highlightMatches(nodes, query) {
    const search = searchPattern(query);
    for (const node of nodes) updateHighlight(node, node.textContent, search);
  }

  function highlight(node, text, search) {
    if (!search) {
      node.textContent = text;
      return;
    }
    let from = 0;
    for (const hit of text.matchAll(search)) {
      node.append(text.slice(from, hit.index), element("mark", "", hit[0]));
      from = hit.index + hit[0].length;
    }
    node.append(text.slice(from));
  }

  function updateHighlight(node, text, search) {
    // Keep an untouched text node (and any selection in it) when only the
    // other field matched. These fields contain plain text and marks only.
    if (!node.childElementCount && (!search || text.search(search) < 0)) return;
    node.replaceChildren();
    highlight(node, text, search);
  }

  function toggleGroup(event) {
    const button = event.currentTarget;
    const output = button.closest("#logs");
    const view = views.get(output);
    const {keys, open} = button.parentElement.logItem;
    for (const key of keys) {
      if (open) view.expanded.delete(key);
      else view.expanded.add(key);
    }
    draw(output, view);
    output.dispatchEvent(new CustomEvent("log-grouping-change", {
      bubbles: true, detail: {grouped: Number(output.dataset.grouped)},
    }));
  }

  // Only large event pages benefit from skipping offscreen content during a
  // theme change. Reserve each row's actual height so wrapping and date
  // headings don't shift the scrollbar. Each measurement is one-shot.
  const sizeThreshold = 320;
  function resetSize(row) {
    if (!row.style.contentVisibility) return;
    row.style.contentVisibility = "";
    row.style.containIntrinsicBlockSize = "";
  }

  function trackSizes(output) {
    let width;
    let large = false;
    let resizedRows = false;
    const pending = new Map();
    function applySizes() {
      for (const [target, height] of pending) {
        if (target.parentElement !== output) continue;
        target.style.containIntrinsicBlockSize = height + "px";
        target.style.contentVisibility = "auto";
      }
      // Fractional zoom can round each placeholder by a fraction of a
      // pixel. Recheck the position once after the new heights take effect.
      if (resizedRows && pending.size) output.dispatchEvent(new Event("log-reflow"));
      resizedRows = false;
      pending.clear();
    }
    const sizes = new ResizeObserver(entries => {
      for (const {target, contentRect} of entries) {
        if (!contentRect.height) continue;
        sizes.unobserve(target);
        // Paint the fully measured list before changing containment. Writing
        // here would force a second layout of the whole page before first paint.
        if (!pending.size) requestAnimationFrame(applySizes);
        pending.set(target, contentRect.height);
      }
    });
    function update(resized = false) {
      pending.clear();
      sizes.disconnect();
      if (!large && output.childElementCount <= sizeThreshold) return;
      large = output.childElementCount > sizeThreshold;
      resizedRows = large && resized;
      for (const row of output.children) {
        if (resized || !large) resetSize(row);
        if (large && row.logItem?.message && !row.style.contentVisibility) sizes.observe(row);
      }
    }
    new ResizeObserver(([{contentRect}]) => {
      if (!contentRect.width) return;
      if (width && contentRect.width !== width) update(true);
      width = contentRect.width;
      // Restore the reader's position only after dropping stale row heights.
      output.dispatchEvent(new Event("log-reflow"));
    }).observe(output);
    return update;
  }

  // Keep search and copying consistent with the formatted text. The original
  // row stays in the snapshot for the source toggle.
  const totals = /^(.{1,160}?) · (\d+(?:\.\d+)?) с · (принято|успешно|успешных) (\d+)(?: · проверено (\d+))? · пропусков (\d+) · ошибок (\d+)(?: · код ([a-z_]+))?$/;
  function workerEvent(row) {
    if (row.text.length > 1024) return row;
    const match = header.exec(row.text);
    if (!match) return row;
    const run = trace.exec(match[4]);
    if (!run && !row.converted) return row;
    const message = run ? run[2] : match[4];
    const prefix = row.text.slice(0, -message.length);
    const summary = totals.exec(message);
    if (!summary) {
      const shown = message.replace(/(до конца интервала |оставалось )(\d{2,10}) с$/,
        (source, label, seconds) => Number(seconds) >= 60 ? label + formatDuration(seconds) : source);
      return shown === message ? row : {...row, text: prefix + shown};
    }
    const [, title, duration, name, accepted, checked, skipped, errors, reason] = summary;
    const elapsed = duration.replace(".", ",") + " с";
    const counters = [
      [name === "принято" ? "Принято" : "Успешно", accepted, "accepted"],
      ["Проверено", checked, "checked"], ["Пропуски", skipped, "skipped"], ["Ошибки", errors, "failed"],
    ].filter(([, value]) => Number(value));
    const detail = !reason || reason === "dry_run" ? "" :
      Object.hasOwn(runReasons, reason) ? runReasons[reason] : "код " + reason;
    const parts = [title, elapsed, ...counters.map(([label, value]) => label + " " + value), detail];
    return {...row, text: prefix + parts.filter(Boolean).join(" · "), stats: {title, elapsed, counters, detail}};
  }

  function renderMessage(body, item, search) {
    if (search || !item.stats) return highlight(body, item.message, search);
    const {title, elapsed, counters, detail} = item.stats;
    body.classList.add("log-totals");
    body.append(element("strong", "", title), element("span", "log-duration", elapsed));
    for (const [label, value, tone] of counters) {
      const counter = element("span", "log-counter " + tone, label + " ");
      counter.append(element("b", "", value));
      body.append(counter);
    }
    if (detail) body.append(element("span", "log-code", detail));
  }

  function setLine(node, item, day, search) {
    if (node.logItem) resetSize(node);
    const kind = Object.hasOwn(levels, item.kind) ? item.kind : "";
    node.className = "log-line " + kind;
    node.dataset.kind = kind;
    node.logItem = item;
    node.logDay = day;
    if (!item.message) {
      node.classList.add("log-plain");
      node.replaceChildren();
      highlight(node, item.text, search);
      return;
    }
    node.classList.add("log-event");
    node.replaceChildren();
    if (day) {
      const heading = element("span", "log-day", item.date);
      if (item.run) heading.append(element("span", "log-run", "Запуск #" + item.run));
      node.append(heading);
    }
    const time = element("time", "log-time");
    highlight(time, item.time, search);
    time.title = item.date + " " + item.time;
    const label = element("span", "log-level", levels[kind] || "Запись");
    label.title = label.textContent;
    const body = element("span", "log-message");
    renderMessage(body, item, search);
    node.append(time, label, body);
    if (item.count > 1) {
      const button = element("button", "log-repeat");
      button.type = "button";
      button.addEventListener("click", toggleGroup);
      node.append(button);
      updateRepeat(button, item);
    }
  }

  function updateRepeat(button, item) {
    resetSize(button.parentElement);
    const label = item.open ? "Свернуть повторения" : "Показать повторения";
    const interval = item.firstTime + " – " + item.time;
    button.textContent = item.open ? "Свернуть" : "×" + item.count;
    button.title = label + " · " + interval;
    button.setAttribute("aria-label", label + ", записей " + item.count + ", " + interval);
    button.setAttribute("aria-expanded", String(item.open));
  }

  // At most ten layout reads for a 900-row page, even near the bottom.
  function firstVisibleLogRow(output, nodes, edge = output.getBoundingClientRect().top + 1) {
    let low = 0;
    let high = nodes.length;
    while (low < high) {
      const middle = (low + high) >>> 1;
      if (nodes[middle].getBoundingClientRect().bottom <= edge) low = middle + 1;
      else high = middle;
    }
    return nodes[low];
  }

  function draw(output, view) {
    const {rows, retained} = prepareRows(view.groups, view.expanded);
    // Search temporarily shows every occurrence as a separate row.
    if (!view.raw && !view.query) view.expanded = retained;
    const grouped = String(view.length - rows.length);
    if (output.dataset.grouped !== grouped) output.dataset.grouped = grouped;
    const old = Array.from(output.children);
    const follow = !view.pin && view.technical && output.scrollTop + output.clientHeight >= output.scrollHeight - 2;
    const anchor = !follow && (view.pin || output.scrollTop > 0) && firstVisibleLogRow(output, old);
    const anchorTop = () => (anchor.querySelector(".log-time") || anchor).getBoundingClientRect().top;
    const shift = anchor ? anchorTop() : 0;

    // Reconcile by line text, preserving selection, focus and unchanged DOM
    // nodes when either end of a bounded page changes.
    const pool = new Map();
    for (let i = old.length - 1; i >= 0; --i) {
      const text = old[i].logItem?.text;
      if (!pool.has(text)) pool.set(text, []);
      pool.get(text).push(old[i]);
    }
    const focus = document.activeElement;
    const focusedKeys = focus?.classList.contains("log-repeat") && output.contains(focus)
      ? new Set(focus.parentElement.logItem.keys) : null;
    let restoreFocus;
    const next = rows.map((item, index) => {
      const node = pool.get(item.text)?.pop() || document.createElement("span");
      const prev = node.logItem;
      const previous = rows[index - 1];
      const day = Boolean(item.date && (item.date !== previous?.date || item.run !== previous?.run));
      const queryChanged = node.logQuery !== view.query;
      if (!prev || prev.kind !== item.kind || prev.message !== item.message || day !== node.logDay ||
          Boolean(prev.count) !== Boolean(item.count) || (queryChanged && (!item.message || item.stats || prev.stats))) {
        setLine(node, item, day, view.search);
      } else if (queryChanged) {
        resetSize(node);
        updateHighlight(node.querySelector(".log-time"), item.time, view.search);
        updateHighlight(node.querySelector(".log-message"), item.message, view.search);
        node.logItem = item;
      } else if (item.count) {
        node.logItem = item;
        if (prev.count !== item.count || prev.open !== item.open || prev.firstTime !== item.firstTime) {
          updateRepeat(node.lastElementChild, item);
        }
      } else node.logItem = item;
      node.logQuery = view.query;
      if (focusedKeys && !restoreFocus && item.keys?.some(key => focusedKeys.has(key))) {
        restoreFocus = node.lastElementChild;
      }
      return node;
    });

    if (!old.length) {
      output.replaceChildren(...next);
    } else {
      for (const remaining of pool.values()) for (const node of remaining) node.remove();
      let cursor = output.firstElementChild;
      for (const node of next) {
        if (node === cursor) cursor = cursor.nextElementSibling;
        else output.insertBefore(node, cursor);
      }
    }
    if (restoreFocus && document.activeElement !== restoreFocus) restoreFocus.focus({preventScroll: true});
    view.updateSizes ??= trackSizes(output);
    view.updateSizes();
    if (follow) output.scrollTop = output.scrollHeight;
    else if (anchor && anchor.isConnected) {
      // DOM rectangles include CSS zoom, but scrollTop uses the unscaled units.
      output.scrollTop += (anchorTop() - shift) / (output.currentCSSZoom || 1);
    }
  }

  function renderLogLines(lines, technical, pin = false) {
    const output = document.querySelector("#logs");
    const query = document.querySelector("#log-search").value.trim();
    const raw = document.querySelector("#log-raw").getAttribute("aria-pressed") === "true";
    const previous = views.get(output);
    const view = {
      technical, raw, query, pin, length: lines.length, updateSizes: previous?.updateSizes,
      groups: journalRows(lines, raw, query, technical),
      expanded: (output.childElementCount && previous?.expanded) || new Set(),
      search: searchPattern(query),
    };
    views.set(output, view);
    draw(output, view);
  }

  return {journalRows, renderLogLines, firstVisibleLogRow, workerEvent, highlightMatches, searchPattern};
})();
