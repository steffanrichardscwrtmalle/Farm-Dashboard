/**
 * Tables that scroll with the page instead of inside their own box.
 *
 * Mark the table's wrapper with data-page-scroll. The wrapper keeps horizontal
 * scrolling but loses any vertical cap (see the [data-page-scroll] rule in base.html).
 * position: sticky cannot escape an overflow container, so while the real header row
 * is above the viewport a copy of it is pinned below any fixed/sticky top bar, with its
 * scrollLeft synced to the wrapper. Clicks on the copy are forwarded to the real header,
 * so sorting and select-all keep working. Wide tables also get a horizontal scrollbar
 * pinned to the bottom of the viewport while the wrapper's own scrollbar is off screen.
 *
 * Optional: set --page-sticky-top (any CSS length resolved to px) on :root to reserve
 * extra space at the top, e.g. for a page-specific sticky toolbar.
 */
(function () {
  const SELECTOR = "[data-page-scroll]";
  const states = new Set();
  let raf = 0;

  function stickyTop() {
    let top = 0;
    const bar = document.querySelector(".topbar");
    if (bar) {
      const pos = getComputedStyle(bar).position;
      if (pos === "fixed" || pos === "sticky") top = Math.max(0, bar.getBoundingClientRect().bottom);
    }
    const extra = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--page-sticky-top"));
    if (Number.isFinite(extra)) top += extra;
    return top;
  }

  function headerOf(wrap) {
    const table = wrap.querySelector("table");
    return table && table.tHead && table.tHead.rows.length ? { table, thead: table.tHead } : null;
  }

  function pathTo(root, node) {
    const path = [];
    while (node && node !== root) {
      const parent = node.parentElement;
      if (!parent) return null;
      const siblings = [...parent.children].filter((el) => !el.classList.contains("page-scroll-pseudo"));
      path.unshift(siblings.indexOf(node));
      node = parent;
    }
    return node === root ? path : null;
  }

  function follow(root, path) {
    let node = root;
    for (const index of path) {
      node = node && node.children[index];
      if (!node) return null;
    }
    return node || null;
  }

  // Header styles often come from #id or ancestor selectors that the copy can't match,
  // so the computed look of each header cell is copied inline.
  const CELL_PROPS = [
    "background-color", "background-image", "color", "font-family", "font-size", "font-weight",
    "font-style", "line-height", "letter-spacing", "text-transform", "text-align", "vertical-align",
    "white-space", "padding-top", "padding-right", "padding-bottom", "padding-left",
    "border-top-width", "border-top-style", "border-top-color",
    "border-right-width", "border-right-style", "border-right-color",
    "border-bottom-width", "border-bottom-style", "border-bottom-color",
    "border-left-width", "border-left-style", "border-left-color",
    "position", "left", "z-index", "box-shadow", "cursor", "overflow", "text-overflow",
    "display", "visibility",
  ];
  const TABLE_PROPS = ["border-collapse", "border-spacing", "font-family", "font-size", "color", "table-layout"];

  function copyStyles(src, dest, props) {
    const cs = getComputedStyle(src);
    props.forEach((prop) => dest.style.setProperty(prop, cs.getPropertyValue(prop)));
  }

  function pseudoText(el, which) {
    const content = getComputedStyle(el, which).content;
    if (!content || content === "none" || content === "normal") return "";
    const m = content.match(/^"(.*)"$/s);
    return m ? m[1].replace(/\\(.)/g, "$1") : "";
  }

  function build(state) {
    const found = headerOf(state.wrap);
    state.dirty = false;
    state.thead = found ? found.thead : null;
    state.cloneHead = null;
    state.inner.replaceChildren();
    if (!found) return;
    const { table, thead } = found;
    const clone = document.createElement("table");
    clone.dataset.sortable = "off";
    copyStyles(table, clone, TABLE_PROPS);
    clone.style.width = `${table.getBoundingClientRect().width}px`;
    clone.style.margin = "0";
    const cloneHead = thead.cloneNode(true);
    cloneHead.removeAttribute("id");
    cloneHead.removeAttribute("class");
    cloneHead.querySelectorAll("[id]").forEach((el) => el.removeAttribute("id"));
    const srcRows = thead.rows;
    [...cloneHead.rows].forEach((row, r) => {
      const srcRow = srcRows[r];
      row.removeAttribute("class");
      row.style.height = `${srcRow.getBoundingClientRect().height}px`;
      row.style.backgroundColor = getComputedStyle(srcRow).backgroundColor;
      [...row.cells].forEach((cell, c) => {
        const src = srcRow.cells[c];
        if (!src) return;
        copyStyles(src, cell, CELL_PROPS);
        if (cell.style.position !== "sticky") cell.style.position = "static";
        cell.style.top = "auto";
        const w = `${src.getBoundingClientRect().width}px`;
        cell.style.boxSizing = "border-box";
        cell.style.width = w;
        cell.style.minWidth = w;
        cell.style.maxWidth = w;
        const before = pseudoText(src, "::before");
        const after = pseudoText(src, "::after");
        cell.removeAttribute("class");
        if (before) cell.prepend(Object.assign(document.createElement("span"), { textContent: before, className: "page-scroll-pseudo" }));
        if (after) cell.append(Object.assign(document.createElement("span"), { textContent: after, className: "page-scroll-pseudo" }));
      });
    });
    const srcInputs = thead.querySelectorAll("input");
    cloneHead.querySelectorAll("input").forEach((input, i) => {
      const src = srcInputs[i];
      if (!src) return;
      input.checked = src.checked;
      input.indeterminate = src.indeterminate;
      input.value = src.value;
    });
    clone.appendChild(cloneHead);
    const wrapRect = state.wrap.getBoundingClientRect();
    const offset = table.getBoundingClientRect().left - wrapRect.left - state.wrap.clientLeft + state.wrap.scrollLeft;
    state.inner.style.paddingLeft = `${Math.max(0, offset)}px`;
    state.inner.style.width = `${state.wrap.scrollWidth}px`;
    state.inner.appendChild(clone);
    state.cloneHead = cloneHead;
  }

  function place(state, top, vh) {
    const { wrap, head, bar } = state;
    if (!wrap.isConnected) {
      teardown(state);
      return;
    }
    if (!head.isConnected || !bar.isConnected) document.body.append(head, bar);
    const rect = wrap.getBoundingClientRect();
    // A page can opt back into an inner scroll (e.g. a split view); its own sticky header then applies.
    const shown = rect.height > 0 && rect.width > 0 && getComputedStyle(wrap).overflowY === "hidden";

    const found = shown ? headerOf(wrap) : null;
    const theadRect = found ? found.thead.getBoundingClientRect() : null;
    const wantHead = !!theadRect && theadRect.height > 0 && theadRect.top < top && rect.bottom > top + theadRect.height;
    if (wantHead) {
      if (state.dirty || state.thead !== found.thead || !state.cloneHead) build(state);
      head.style.top = `${Math.min(top, rect.bottom - theadRect.height)}px`;
      head.style.left = `${rect.left + wrap.clientLeft}px`;
      head.style.width = `${wrap.clientWidth}px`;
      head.scrollLeft = wrap.scrollLeft;
    }
    head.hidden = !wantHead || !state.cloneHead;

    const overflowing = wrap.scrollWidth > wrap.clientWidth + 1;
    const wantBar = shown && overflowing && rect.top < vh - 48 && rect.bottom > vh;
    if (wantBar) {
      bar.style.left = `${rect.left + wrap.clientLeft}px`;
      bar.style.width = `${wrap.clientWidth}px`;
      bar.firstElementChild.style.width = `${wrap.scrollWidth}px`;
      if (Math.abs(bar.scrollLeft - wrap.scrollLeft) > 1) bar.scrollLeft = wrap.scrollLeft;
    }
    bar.hidden = !wantBar;
  }

  function updateAll() {
    raf = 0;
    if (!states.size) return;
    const top = stickyTop();
    const vh = window.innerHeight || document.documentElement.clientHeight;
    states.forEach((state) => place(state, top, vh));
  }

  function schedule() {
    if (!raf) raf = requestAnimationFrame(updateAll);
  }

  function markDirty(state) {
    state.dirty = true;
    schedule();
  }

  function forwardClick(state, event) {
    if (!state.cloneHead || !state.thead) return;
    let target = event.target;
    if (target.classList && target.classList.contains("page-scroll-pseudo")) target = target.parentElement;
    const path = pathTo(state.cloneHead, target);
    if (!path) return;
    const original = follow(state.thead, path);
    event.preventDefault();
    event.stopPropagation();
    if (!original) return;
    const control = target.closest("a, button, input, select, textarea, label");
    if (control && !(target.matches("input[type='checkbox'], input[type='radio']"))) {
      // Popovers anchor to the real control, so bring it into view first.
      original.scrollIntoView({ block: "nearest" });
      if (typeof original.focus === "function") original.focus({ preventScroll: true });
    }
    original.click();
    markDirty(state);
  }

  function setup(wrap) {
    if (wrap._pageScroll) return;
    const head = document.createElement("div");
    head.className = "page-scroll-head";
    head.setAttribute("aria-hidden", "true");
    head.hidden = true;
    const inner = document.createElement("div");
    inner.className = "page-scroll-head-inner";
    head.appendChild(inner);
    const bar = document.createElement("div");
    bar.className = "page-scroll-hbar";
    bar.setAttribute("aria-hidden", "true");
    bar.hidden = true;
    bar.appendChild(document.createElement("div"));
    document.body.append(head, bar);

    const state = { wrap, head, inner, bar, thead: null, cloneHead: null, dirty: true };
    wrap._pageScroll = state;
    states.add(state);

    state.observer = new MutationObserver(() => markDirty(state));
    state.observer.observe(wrap, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ["class", "style", "hidden", "colspan"] });
    if (typeof ResizeObserver === "function") {
      state.resize = new ResizeObserver(() => markDirty(state));
      state.resize.observe(wrap);
      const table = wrap.querySelector("table");
      if (table) state.resize.observe(table);
    }
    wrap.addEventListener("scroll", () => {
      head.scrollLeft = wrap.scrollLeft;
      if (!bar.hidden && Math.abs(bar.scrollLeft - wrap.scrollLeft) > 1) bar.scrollLeft = wrap.scrollLeft;
    }, { passive: true });
    wrap.addEventListener("change", (event) => {
      if (event.target.closest("thead")) markDirty(state);
    });
    bar.addEventListener("scroll", () => {
      if (Math.abs(wrap.scrollLeft - bar.scrollLeft) > 1) wrap.scrollLeft = bar.scrollLeft;
    }, { passive: true });
    head.addEventListener("click", (event) => forwardClick(state, event), true);
    head.addEventListener("wheel", (event) => {
      if (Math.abs(event.deltaX) > Math.abs(event.deltaY)) {
        wrap.scrollLeft += event.deltaX;
        event.preventDefault();
      }
    }, { passive: false });
    schedule();
  }

  function teardown(state) {
    states.delete(state);
    if (state.observer) state.observer.disconnect();
    if (state.resize) state.resize.disconnect();
    state.head.remove();
    state.bar.remove();
    delete state.wrap._pageScroll;
  }

  function scan(root) {
    if (!root || root.nodeType !== 1) return;
    if (root.matches(SELECTOR)) setup(root);
    root.querySelectorAll(SELECTOR).forEach(setup);
  }

  function start() {
    scan(document.body);
    new MutationObserver((records) => {
      records.forEach((record) => {
        record.addedNodes.forEach(scan);
        if (record.type === "attributes" && record.target.matches(SELECTOR)) setup(record.target);
      });
      states.forEach((state) => {
        if (!state.wrap.isConnected) teardown(state);
      });
    }).observe(document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ["data-page-scroll"] });
    window.addEventListener("scroll", schedule, { passive: true, capture: true });
    window.addEventListener("resize", () => {
      states.forEach((state) => { state.dirty = true; });
      schedule();
    });
    window.addEventListener("load", () => {
      states.forEach((state) => { state.dirty = true; });
      schedule();
    });
  }

  window.PageScrollTables = {
    refresh() {
      scan(document.body);
      states.forEach((state) => { state.dirty = true; });
      schedule();
    },
  };

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
