/* Scroll chat to bottom (throttled via rAF to avoid layout thrashing) */
let _scrollPending = false;
function scrollChat() {
    if (_scrollPending) return;
    _scrollPending = true;
    requestAnimationFrame(function() {
        const el = document.getElementById("chat-messages");
        if (el) el.scrollTop = el.scrollHeight;
        _scrollPending = false;
    });
}

/* Read a cookie value by name */
function getCookie(name) {
    const match = document.cookie.match(new RegExp("(^| )" + name + "=([^;]+)"));
    return match ? decodeURIComponent(match[2]) : "";
}

/* --- Dark Mode (Tailwind: class="dark" on <html>) --- */

function applyTheme(theme) {
    if (theme === "dark") {
        document.documentElement.classList.add("dark");
    } else {
        document.documentElement.classList.remove("dark");
    }
    localStorage.setItem("niles_theme", theme);
}

function toggleTheme() {
    const isDark = document.documentElement.classList.contains("dark");
    applyTheme(isDark ? "light" : "dark");
}

/* Theme is applied early in theme.js (loaded in <head>) to prevent FOUC */

/* --- Markdown rendering --- */

function renderMarkdown(el) {
    if (!el || el.dataset.rendered) return;
    const raw = el.textContent;
    if (typeof marked !== "undefined" && typeof DOMPurify !== "undefined") {
        el.innerHTML = DOMPurify.sanitize(marked.parse(raw));
    }
    el.dataset.rendered = "1";
}

function renderAllMarkdown() {
    document.querySelectorAll(".markdown:not([data-rendered])").forEach(renderMarkdown);
}

/* --- Timestamp helpers --- */

function formatLocalTime(d) {
    const dd = String(d.getDate()).padStart(2, "0");
    const mm = String(d.getMonth() + 1).padStart(2, "0");
    const hh = String(d.getHours()).padStart(2, "0");
    const min = String(d.getMinutes()).padStart(2, "0");
    return dd + "." + mm + ". " + hh + ":" + min;
}

function formatTimestamp() {
    return formatLocalTime(new Date());
}

function formatISOToLocal(isoStr) {
    const d = new Date(isoStr);
    if (isNaN(d.getTime())) return isoStr;
    return formatLocalTime(d);
}

function convertTimestamps() {
    document.querySelectorAll("[data-iso]:not([data-converted])").forEach(function(el) {
        el.textContent = formatISOToLocal(el.dataset.iso);
        el.dataset.converted = "1";
    });
}

/* --- Chat message helpers (bubble layout with avatars) --- */

function getUserAvatarHTML() {
    const messagesEl = document.getElementById("chat-messages");
    const url = messagesEl ? messagesEl.dataset.userAvatar : "";
    if (url) {
        const img = document.createElement("img");
        img.src = url;
        img.alt = "";
        img.className = "w-9 h-9 rounded-full shrink-0 mt-0.5";
        img.referrerPolicy = "no-referrer";
        return img.outerHTML;
    }
    return '<div class="w-9 h-9 rounded-full shrink-0 mt-0.5 bg-blue-500 flex items-center justify-center text-white text-xs font-bold">Du</div>';
}

function createUserBubble(text) {
    const div = document.createElement("div");
    div.className = "flex items-start gap-3 mb-4 flex-row-reverse";
    div.innerHTML =
        getUserAvatarHTML() +
        '<div class="max-w-[75%]">' +
        '<div class="flex items-baseline gap-2 mb-1 justify-end">' +
        '<span class="text-[0.6rem] text-zinc-400 dark:text-zinc-500">' + formatTimestamp() + '</span>' +
        '<span class="text-xs font-medium text-zinc-500 dark:text-zinc-400">Du</span>' +
        '</div>' +
        '<div class="whitespace-pre-wrap break-words px-4 py-2.5 rounded-2xl rounded-tr-md bg-blue-500 text-white" data-user-content></div>' +
        '</div>';
    div.querySelector("[data-user-content]").textContent = text;
    return div;
}

function createAssistantBubble() {
    const div = document.createElement("div");
    div.className = "flex items-start gap-3 mb-4";
    div.innerHTML =
        '<img src="/static/img/niles-avatar.webp" alt="Niles" class="w-9 h-9 rounded-full shrink-0 mt-0.5">' +
        '<div class="max-w-[75%]">' +
        '<div class="flex items-baseline gap-2 mb-1">' +
        '<span class="text-xs font-medium text-zinc-500 dark:text-zinc-400">Niles</span>' +
        '<span class="text-[0.6rem] text-zinc-400 dark:text-zinc-500">' + formatTimestamp() + '</span>' +
        '</div>' +
        '<div class="whitespace-pre-wrap break-words px-4 py-2.5 rounded-2xl rounded-tl-md bg-zinc-100 dark:bg-zinc-800 text-zinc-900 dark:text-zinc-100 markdown"></div>' +
        '</div>';
    return div;
}

function _getToggleParam(form, name) {
    var el = form.elements.namedItem(name);
    return el ? "&" + name + "=" + el.value : "";
}

/* --- Chat streaming (SSE) --- */

let chatStreaming = false;
let chatAbortController = null;

async function handleChatSubmit(form) {
    if (chatStreaming) return;

    const input = form.querySelector("[name='message']");
    const message = input.value.trim();
    if (!message) return;

    const messagesEl = document.getElementById("chat-messages");
    const indicator = document.getElementById("thinking-indicator");
    const submitBtn = form.querySelector("button[type='submit']");

    /* Remove empty state */
    const empty = messagesEl.querySelector(".chat-empty");
    if (empty) empty.remove();

    /* Show user bubble immediately */
    messagesEl.appendChild(createUserBubble(message));
    input.value = "";
    /* Reset auto-grow mirror */
    const mirror = input.parentNode && input.parentNode.querySelector("[data-autogrow-mirror]");
    if (mirror) mirror.textContent = "";
    scrollChat();

    /* Show thinking indicator + disable button */
    chatStreaming = true;
    chatAbortController = new AbortController();
    if (indicator) indicator.classList.remove("hidden");
    if (submitBtn) submitBtn.disabled = true;
    scrollChat();

    try {
        const response = await fetch("/ui/api/chat/stream", {
            method: "POST",
            headers: {
                "Content-Type": "application/x-www-form-urlencoded",
                "X-CSRF-Token": getCookie("niles_csrf"),
            },
            body: "message=" + encodeURIComponent(message)
                + _getToggleParam(form, "web_search") + _getToggleParam(form, "notion_search")
                + _getToggleParam(form, "chat"),
            signal: chatAbortController.signal,
        });

        if (!response.ok) {
            throw new Error("HTTP " + response.status);
        }

        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        let bubble = null;
        let content = null;
        let rawText = "";

        /* Iterative stream reader (no recursive Promise chain) */
        while (true) {
            const { done, value } = await reader.read();
            if (done) {
                if (content) renderMarkdown(content);
                break;
            }

            buffer += decoder.decode(value, { stream: true });
            const lines = buffer.split("\n");
            buffer = lines.pop(); /* Keep incomplete line in buffer */

            for (let i = 0; i < lines.length; i++) {
                const line = lines[i];
                if (!line.startsWith("data: ")) continue;
                try {
                    const item = JSON.parse(line.slice(6));
                    if (item.type === "chunk") {
                        /* Create bubble on first chunk (not earlier) */
                        if (!bubble) {
                            if (indicator) indicator.classList.add("hidden");
                            bubble = createAssistantBubble();
                            messagesEl.appendChild(bubble);
                            content = bubble.querySelector(".markdown");
                        }
                        rawText += item.text;
                        content.textContent = rawText;
                        scrollChat();
                    }
                    if (item.type === "status") {
                        /* Keep thinking indicator visible during tool calls */
                        if (!bubble && indicator) {
                            indicator.classList.remove("hidden");
                        }
                    }
                    if (item.type === "clear") {
                        /* LLM output was a text-based tool call — clear it */
                        rawText = "";
                        if (content) content.textContent = "";
                        if (bubble) {
                            bubble.remove();
                            bubble = null;
                            content = null;
                        }
                    }
                    if (item.type === "done") {
                        if (indicator) indicator.classList.add("hidden");
                        if (content) renderMarkdown(content);
                    }
                } catch (e) { /* ignore parse errors */ }
            }
        }
    } catch (err) {
        if (err.name === "AbortError") return; /* User cancelled */
        if (indicator) indicator.classList.add("hidden");
        const errBubble = createAssistantBubble();
        messagesEl.appendChild(errBubble);
        errBubble.querySelector(".markdown").textContent = "Entschuldigung, ein Fehler ist aufgetreten.";
    } finally {
        chatStreaming = false;
        chatAbortController = null;
        if (submitBtn) submitBtn.disabled = false;
        scrollChat();
    }
}

/* --- Init --- */

document.addEventListener("DOMContentLoaded", function() {
    scrollChat();
    convertTimestamps();
    renderAllMarkdown();

    /* Chat form: custom submit handler (not htmx) */
    const chatForm = document.getElementById("chat-form");
    if (chatForm) {
        chatForm.addEventListener("submit", function(e) {
            e.preventDefault();
            handleChatSubmit(chatForm);
        });
    }
});

/* Toggle buttons: event-delegated (robust to DOM timing), CSS-driven active
   state (via aria-pressed), and sticky across reloads via localStorage. */
var TOGGLE_ON_COLOR = { "notion_search": "#9333ea" };
function _applyToggle(btn, hiddenName, on) {
    btn.setAttribute("aria-pressed", String(on));
    /* Inline styles guarantee the active look wins over Tailwind utility
       classes (which otherwise override a @layer components rule). */
    btn.style.backgroundColor = on ? (TOGGLE_ON_COLOR[hiddenName] || "#2563eb") : "";
    btn.style.color = on ? "#ffffff" : "";
    var form = btn.closest("form");
    var hidden = form && form.querySelector("[name='" + hiddenName + "']");
    if (hidden) hidden.value = on ? "true" : "false";
}
function initToggle(selector, hiddenName) {
    /* Restore sticky state on load. */
    var btn = document.querySelector(selector);
    if (btn) {
        var saved = null;
        try { saved = localStorage.getItem("toggle:" + hiddenName); }
        catch (e) { console.warn("Schalterstatus konnte nicht geladen werden.", e); }
        _applyToggle(btn, hiddenName, saved === null ? btn.getAttribute("aria-pressed") === "true" : saved === "1");
    }
    /* Delegated click handler — works no matter when the button renders. */
    document.body.addEventListener("click", function(e) {
        var b = e.target.closest(selector);
        if (!b) return;
        e.preventDefault();
        var on = b.getAttribute("aria-pressed") !== "true";
        _applyToggle(b, hiddenName, on);
        try { localStorage.setItem("toggle:" + hiddenName, on ? "1" : "0"); }
        catch (e) { console.warn("Schalterstatus konnte nicht gespeichert werden.", e); }
    });
}
initToggle("[data-search-toggle]", "web_search");
initToggle("[data-notion-toggle]", "notion_search");

/* Dark mode toggle button (CSP-safe, event delegation) */
document.body.addEventListener("click", function(evt) {
    if (evt.target.hasAttribute("data-theme-toggle")) {
        toggleTheme();
    }
});

/* CSRF: include token header on every htmx request (#2) */
document.body.addEventListener("htmx:configRequest", function(evt) {
    const token = getCookie("niles_csrf");
    if (token) {
        evt.detail.headers["X-CSRF-Token"] = token;
    }
});

/* --- Chat sidebar drawer: overlay on mobile, inline collapsible on md+ --- */
(function() {
    const MD = "(min-width: 768px)";
    const KEY = "niles_sidebar_collapsed"; /* desktop preference */

    function sidebar()   { return document.getElementById("chat-sidebar"); }
    function backdrop()  { return document.querySelector("[data-sidebar-backdrop]"); }
    function toggleBtn() { return document.querySelector("[data-sidebar-toggle]"); }
    function isDesktop() { return window.matchMedia(MD).matches; }

    function isOpen() {
        const sb = sidebar();
        if (!sb) return false;
        return isDesktop() ? !sb.classList.contains("is-collapsed")
                           : sb.classList.contains("is-open");
    }

    function syncA11y() {
        const sb = sidebar(); if (!sb) return;
        const open = isOpen();
        const btn = toggleBtn();
        if (btn) btn.setAttribute("aria-expanded", String(open));
        /* Hide the off-screen mobile drawer from focus + the a11y tree */
        if (!isDesktop() && !open) sb.setAttribute("inert", "");
        else sb.removeAttribute("inert");
    }

    function openSidebar() {
        const sb = sidebar(); if (!sb) return;
        if (isDesktop()) {
            sb.classList.remove("is-collapsed");
            try { localStorage.setItem(KEY, "0"); } catch (e) { /* ignore */ }
            syncA11y();
        } else {
            sb.classList.add("is-open");
            const bd = backdrop(); if (bd) bd.classList.add("is-open");
            syncA11y();
            const first = sb.querySelector("a, button, input");
            if (first) first.focus();
        }
    }

    function closeSidebar(returnFocus) {
        const sb = sidebar(); if (!sb) return;
        if (isDesktop()) {
            sb.classList.add("is-collapsed");
            try { localStorage.setItem(KEY, "1"); } catch (e) { /* ignore */ }
        } else {
            sb.classList.remove("is-open");
            const bd = backdrop(); if (bd) bd.classList.remove("is-open");
        }
        syncA11y();
        if (returnFocus) { const b = toggleBtn(); if (b) b.focus(); }
    }

    document.body.addEventListener("click", function(evt) {
        if (evt.target.closest("[data-sidebar-toggle]")) {
            evt.preventDefault();
            isOpen() ? closeSidebar(true) : openSidebar();
        } else if (evt.target.closest("[data-sidebar-close]")) {
            evt.preventDefault();
            closeSidebar(true);
        } else if (evt.target.closest("[data-sidebar-backdrop]")) {
            closeSidebar(true);
        }
    });

    document.addEventListener("keydown", function(evt) {
        if (evt.key === "Escape" && sidebar() && !isDesktop() && isOpen()) {
            closeSidebar(true);
        }
    });

    /* Reset transient mobile state when crossing the breakpoint */
    window.matchMedia(MD).addEventListener("change", function() {
        const sb = sidebar(); if (!sb) return;
        sb.classList.remove("is-open");
        const bd = backdrop(); if (bd) bd.classList.remove("is-open");
        syncA11y();
    });

    function init() {
        const sb = sidebar(); if (!sb) return;
        if (isDesktop()) {
            let pref = null;
            try { pref = localStorage.getItem(KEY); } catch (e) { /* ignore */ }
            if (pref === "1") sb.classList.add("is-collapsed");
        }
        syncA11y();
    }
    if (document.readyState !== "loading") init();
    else document.addEventListener("DOMContentLoaded", init);
})();

/* --- Chat list: inline rename, inline archive-confirm, keyboard nav (CSP-safe) --- */
(function() {
    function itemOf(el) { return el.closest("[data-chat-item]"); }
    function part(li, sel) { return li.querySelector(sel); }

    /* mode: "row" | "rename" | "confirm" */
    function showMode(li, mode) {
        const row = part(li, "[data-chat-row]");
        const ren = part(li, "[data-chat-rename]");
        const con = part(li, "[data-chat-confirm]");
        if (row) row.classList.toggle("hidden", mode !== "row");
        if (ren) ren.classList.toggle("hidden", mode !== "rename");
        if (con) con.classList.toggle("hidden", mode !== "confirm");
    }
    function resetAll() {
        document.querySelectorAll("[data-chat-item]").forEach(function(li) { showMode(li, "row"); });
    }

    document.body.addEventListener("click", function(evt) {
        const rename = evt.target.closest("[data-rename-chat]");
        if (rename) {
            evt.preventDefault();
            resetAll();
            const li = itemOf(rename);
            showMode(li, "rename");
            const input = part(li, "[data-rename-input]");
            if (input) { input.focus(); input.select(); }
            return;
        }
        const cancelRename = evt.target.closest("[data-rename-cancel]");
        if (cancelRename) {
            evt.preventDefault();
            const li = itemOf(cancelRename);
            showMode(li, "row");
            const btn = part(li, "[data-rename-chat]");
            if (btn) btn.focus();
            return;
        }
        const archive = evt.target.closest("[data-archive-chat]");
        if (archive) {
            evt.preventDefault();
            resetAll();
            const li = itemOf(archive);
            showMode(li, "confirm");
            const cancel = part(li, "[data-archive-cancel]");
            if (cancel) cancel.focus();
            return;
        }
        const cancelArchive = evt.target.closest("[data-archive-cancel]");
        if (cancelArchive) {
            evt.preventDefault();
            const li = itemOf(cancelArchive);
            showMode(li, "row");
            const btn = part(li, "[data-archive-chat]");
            if (btn) btn.focus();
        }
    });

    /* Escape while editing/confirming -> back to display row */
    document.body.addEventListener("keydown", function(evt) {
        if (evt.key !== "Escape") return;
        const li = evt.target.closest("[data-chat-item]");
        if (!li) return;
        const row = part(li, "[data-chat-row]");
        if (!row || !row.classList.contains("hidden")) return; /* already display */
        evt.preventDefault();
        showMode(li, "row");
        const back = part(li, "[data-rename-chat]") || part(li, "[data-archive-chat]");
        if (back) back.focus();
    });

    /* Arrow / Home / End navigation across the chat links */
    document.body.addEventListener("keydown", function(evt) {
        const link = evt.target.closest("[data-chat-link]");
        if (!link) return;
        if (["ArrowDown", "ArrowUp", "Home", "End"].indexOf(evt.key) === -1) return;
        const links = Array.prototype.slice.call(document.querySelectorAll("[data-chat-link]"));
        if (!links.length) return;
        evt.preventDefault();
        const i = links.indexOf(link);
        let next;
        if (evt.key === "ArrowDown") next = links[Math.min(i + 1, links.length - 1)];
        else if (evt.key === "ArrowUp") next = links[Math.max(i - 1, 0)];
        else if (evt.key === "Home") next = links[0];
        else next = links[links.length - 1];
        if (next) next.focus();
    });

    /* A fresh sidebar list (e.g. after rename) always renders in display mode */
    document.body.addEventListener("htmx:afterSwap", function(evt) {
        if (evt.target && evt.target.id === "chat-list") resetAll();
    });
})();

/* Thinking indicator + loading aria-busy on submit buttons (non-chat htmx) */
document.body.addEventListener("htmx:beforeRequest", function(evt) {
    const btn = evt.detail.elt.querySelector("button[type='submit']");
    if (btn) btn.setAttribute("aria-busy", "true");
});

/* Feature flag toggles -- update hidden value and submit form (CSP-safe, no eval) */
document.body.addEventListener("change", function(evt) {
    if (!evt.target.hasAttribute("data-flag-toggle")) return;
    const form = evt.target.closest("form");
    const hidden = form.querySelector("input[type='hidden']");
    hidden.value = evt.target.checked ? "true" : "false";
    htmx.trigger(form, "submit");
});

/* Calendar save -- collect checked values into hidden field before submit (CSP-safe) */
document.body.addEventListener("click", function(evt) {
    if (!evt.target.hasAttribute("data-calendar-save")) return;
    const form = evt.target.closest("form");
    const boxes = form.querySelectorAll("input[name=cal]:checked");
    if (boxes.length === 0) {
        evt.preventDefault();
        return;
    }
    const vals = Array.from(boxes).map(function(b) { return b.value; });
    form.querySelector("#cal-value").value = vals.join(",");
});

/* Calendar checkboxes -- disable save button when nothing is checked */
document.body.addEventListener("change", function(evt) {
    if (evt.target.name !== "cal") return;
    const form = evt.target.closest("form");
    const btn = form.querySelector("[data-calendar-save]");
    const checked = form.querySelectorAll("input[name=cal]:checked").length;
    btn.disabled = checked === 0;
});

document.body.addEventListener("htmx:afterRequest", function(evt) {
    const btn = evt.detail.elt.querySelector("button[type='submit']");
    if (btn) btn.removeAttribute("aria-busy");
});

/* Calendar source add form -- show/hide auth fields based on type + populate hidden fields */
function _syncCalAuthFields() {
    var sel = document.getElementById("cal-source-type");
    var authFields = document.getElementById("caldav-auth-fields");
    if (!sel || !authFields) return;
    if (sel.value === "caldav") {
        authFields.classList.remove("hidden");
    } else {
        authFields.classList.add("hidden");
    }
}

document.body.addEventListener("change", function(evt) {
    if (evt.target.id !== "cal-source-type") return;
    _syncCalAuthFields();
});

/* Init on page load (handles browser form-state restoration which skips change events) */
_syncCalAuthFields();

/* Re-init after HTMX settles (in case the form DOM is swapped) */
document.body.addEventListener("htmx:afterSettle", _syncCalAuthFields);

document.body.addEventListener("click", function(evt) {
    if (!evt.target.hasAttribute("data-calendar-add")) return;
    /* Populate hidden form fields from visible inputs before htmx submit */
    const type = document.getElementById("cal-source-type");
    const name = document.getElementById("cal-source-name");
    const url = document.getElementById("cal-source-url");
    const user = document.getElementById("cal-source-user");
    const password = document.getElementById("cal-source-password");

    if (type) document.getElementById("cal-form-type").value = type.value;
    if (name) document.getElementById("cal-form-name").value = name.value;
    if (url) document.getElementById("cal-form-url").value = url.value;
    if (user) document.getElementById("cal-form-user").value = user.value;
    if (password) document.getElementById("cal-form-password").value = password.value;

    /* Validate URL is provided */
    if (!url || !url.value.trim()) {
        evt.preventDefault();
        return;
    }
});

/* Weather location search -- select a result, show preview with save button */
document.body.addEventListener("click", function(evt) {
    var btn = evt.target.closest("[data-weather-select]");
    if (!btn) return;

    /* Populate hidden form */
    document.getElementById("weather-lat").value = btn.dataset.lat;
    document.getElementById("weather-lon").value = btn.dataset.lon;
    document.getElementById("weather-label").value = btn.dataset.label;

    /* Show selected preview, hide search */
    var selected = document.getElementById("weather-selected");
    var searchInput = document.getElementById("weather-search-input");
    var searchResults = document.getElementById("weather-search-results");
    if (selected) {
        document.getElementById("weather-selected-label").textContent = btn.dataset.label;
        document.getElementById("weather-selected-coords").textContent =
            "(" + btn.dataset.lat + ", " + btn.dataset.lon + ")";
        selected.classList.remove("hidden");
    }
    if (searchInput) searchInput.classList.add("hidden");
    if (searchResults) searchResults.innerHTML = "";
});

/* Weather location -- save button submits the form */
document.body.addEventListener("click", function(evt) {
    if (evt.target.id !== "weather-save-btn") return;
    htmx.trigger(document.getElementById("weather-location-form"), "submit");
});

/* Weather location -- cancel button resets to search */
document.body.addEventListener("click", function(evt) {
    if (evt.target.id !== "weather-cancel-btn") return;
    var selected = document.getElementById("weather-selected");
    var searchInput = document.getElementById("weather-search-input");
    if (selected) selected.classList.add("hidden");
    if (searchInput) {
        searchInput.classList.remove("hidden");
        searchInput.value = "";
        searchInput.focus();
    }
});

/* Render markdown + convert timestamps in content loaded via htmx (history pagination) */
document.body.addEventListener("htmx:afterSettle", function() {
    convertTimestamps();
    renderAllMarkdown();
});

/* Textarea auto-grow: mirror content to invisible div (CSP-safe, no inline styles) */
document.body.addEventListener("input", function(evt) {
    if (!evt.target.hasAttribute("data-autogrow")) return;
    const mirror = evt.target.parentNode.querySelector("[data-autogrow-mirror]");
    if (mirror) mirror.textContent = evt.target.value + "\n";
});

/* Textarea: Enter sends, Shift+Enter inserts newline */
document.body.addEventListener("keydown", function(evt) {
    if (!evt.target.hasAttribute("data-autogrow")) return;
    if (evt.key === "Enter" && !evt.shiftKey) {
        evt.preventDefault();
        const form = evt.target.closest("form");
        if (form) form.requestSubmit();
    }
});
