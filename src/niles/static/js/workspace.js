/* Navigation is server-rendered. Local actions keep the editor and transcript mounted. */
(() => {
    const $ = selector => document.querySelector(selector);
    const root = $(".workspace");
    const status = $("#ws-status");
    const picker = $("#picker");
    const editor = $("#project-dialog");
    const actions = $("#actions");
    const chatRow = id => $(`#chat-list [data-chat-item="${CSS.escape(id)}"]`);
    const projectRow = id => $(`#chat-list [data-drop="${CSS.escape(id)}"]`);
    const current = () => $("#ws-heading").dataset.current;
    const chatUrl = id => "/ui/chat?chat=" + encodeURIComponent(id);
    let undo, selected, dragging;
    let startValues;
    const editorValues = () => new URLSearchParams(new FormData(editor.querySelector("form"))).toString();

    function notice(message, reverse) {
        undo = reverse;
        status.querySelector("span").textContent = message;
        status.querySelector("[data-undo]").hidden = !undo;
        status.hidden = !message;
    }

    function report(error) {
        const dialog = $("dialog[open]");
        if (!dialog) return notice(error.message);
        let alert = dialog.querySelector("[role=alert]");
        if (!alert) {
            alert = document.createElement("p");
            alert.role = "alert";
            dialog.append(alert);
        }
        alert.textContent = error.message;
        alert.scrollIntoView({ block: "nearest" });
    }

    function show(dialog) {
        $("dialog[open]")?.close();
        dialog.querySelector("[role=alert]")?.remove();
        dialog.showModal();
        if (dialog === editor) startValues = editorValues();
    }

    function close(dialog) {
        if (dialog === editor && startValues !== editorValues()
            && !confirm("Ungespeicherte Änderungen verwerfen?")) return;
        dialog.close();
    }

    function expand(button, open) {
        button.setAttribute("aria-expanded", String(open));
        document.getElementById(button.getAttribute("aria-controls")).hidden = !open;
    }

    function filter(input) {
        const list = document.getElementById(input.dataset.filter);
        const term = input.value.trim().toLocaleLowerCase();
        let visible = 0;
        for (const item of list.children) {
            const title = item.querySelector("a,button")?.textContent || "";
            item.hidden = !title.toLocaleLowerCase().includes(term);
            if (!item.hidden) visible++;
        }
        list.nextElementSibling.hidden = visible > 0 || !term;
    }

    function dates() {
        document.querySelectorAll('time[datetime*="T"]').forEach(el => el.textContent = formatISOToLocal(el.dateTime));
    }

    async function load(url) {
        const response = await fetch(url, { cache: "no-store" });
        if (!response.ok || response.redirected) throw new Error("Ansicht nicht verfügbar. Bitte Seite neu laden.");
        return new DOMParser().parseFromString(await response.text(), "text/html");
    }

    async function refresh() {
        const page = await load(current() ? chatUrl(current()) : location.href);
        const open = [...document.querySelectorAll("[data-expand][aria-expanded=true]")].map(el => el.parentNode.dataset.drop);
        const scroll = $("#chat-list").scrollTop;
        const focus = document.activeElement;
        const button = focus.closest("[data-project-menu],[data-chat-menu]");
        for (const old of document.querySelectorAll("[data-refresh]")) {
            const next = page.getElementById(old.id);
            if (!next) throw new Error("Die Ansicht hat sich geändert. Bitte neu laden.");
            old.replaceWith(next);
        }
        for (const id of open) {
            const toggle = projectRow(id)?.querySelector("[data-expand]");
            if (toggle) expand(toggle, true);
        }
        $("#chat-list").scrollTop = scroll;
        document.querySelectorAll(".workspace [data-filter]").forEach(filter);
        dates();
        if (button && !focus.isConnected) {
            const row = button.dataset.chatMenu ? chatRow(button.dataset.chatMenu) : projectRow(button.dataset.projectMenu);
            const next = row?.querySelector("[data-chat-menu],[data-project-menu]");
            (next?.getClientRects().length ? next : $("[data-sidebar-toggle]")).focus({ preventScroll: true });
        }
    }

    async function mutate(method, url, values, success) {
        if (root.ariaBusy === "true") return;
        if (chatStreaming) return report(new Error("Bitte warte, bis die Antwort vollständig ist."));
        root.ariaBusy = "true";
        notice("");
        try {
            let xhr;
            await htmx.ajax(method, "/ui/api/" + url, {
                values, headers: { "X-Workspace": "1" },
                handler: (_, detail) => { xhr = detail.xhr; },
            });
            if (xhr?.status !== 204) {
                const plain = xhr?.getResponseHeader("Content-Type")?.startsWith("text/plain");
                throw new Error(plain ? xhr.responseText : "Änderung nicht bestätigt. Bitte Ansicht prüfen.");
            }
            $("dialog[open]")?.close();
            const redirect = success(xhr);
            if (redirect) location.assign(redirect);
            else await refresh();
        } catch (error) {
            report(error instanceof Error ? error : new Error("Verbindung unterbrochen. Bitte Ansicht prüfen."));
        } finally {
            root.ariaBusy = "false";
        }
    }

    function move(id, from, to, reversing = false) {
        if (from === to) return;
        const name = to && projectRow(to)?.querySelector("a").textContent;
        mutate("POST", `chats/${encodeURIComponent(id)}/move`, { project: to, expected: from || "none" }, () => {
            notice(to ? `Chat nach „${name}“ verschoben.` : "Chat aus Projekt entfernt.",
                reversing ? null : () => move(id, to, from, true));
        });
    }

    function menu(button) {
        const chat = button.dataset.chatMenu;
        const id = chat || button.dataset.projectMenu;
        const row = chat ? chatRow(id) : projectRow(id);
        selected = { id, title: row.querySelector("a").textContent, from: row.dataset.source };
        $("#action-title").textContent = selected.title;
        $("#chat-actions").hidden = !chat;
        $("#project-actions").hidden = !!chat;
        $("[data-remove]").hidden = !selected.from;
        selected.pinned = !!row.querySelector('[aria-label="Angeheftet"]');
        $("[data-pin]").textContent = selected.pinned ? "Loslösen" : "Anheften";
        show(actions);
    }

    function edit(id, forMove = false) {
        const row = id && projectRow(id);
        editor.dataset.id = id;
        editor.dataset.move = String(forMove);
        $("#project-label").textContent = id ? "Projekt bearbeiten" : "Neues Projekt";
        const fields = editor.querySelector("form").elements;
        fields.name.value = id ? row.querySelector("a").textContent : "";
        fields.instructions.value = id ? row.querySelector("template").content.textContent : "";
        editor.querySelector("[type=submit]").textContent = id ? "Speichern" : "Anlegen";
        show(editor);
    }

    editor.querySelector("form").addEventListener("submit", event => {
        event.preventDefault();
        const id = editor.dataset.id;
        const values = Object.fromEntries(new FormData(event.target));
        if (!values.name.trim()) return report(new Error("Bitte gib einen Projektnamen ein."));
        mutate(id ? "PATCH" : "POST", id ? `projects/${id}` : "projects", values, xhr => {
            if (id) return notice("Gespeichert. Die Anweisungen gelten für künftige Antworten.");
            const target = xhr.getResponseHeader("X-Project-ID");
            if (!target) throw new Error("Projekt-ID fehlt. Bitte die Projektübersicht prüfen.");
            if (editor.dataset.move !== "true") return `/ui/projects/${target}`;
            notice("Projekt angelegt. Der Chat wurde noch nicht verschoben.");
            if (confirm(`Chat nach „${values.name}“ verschieben?`)) {
                editor.dataset.destination = target;
            }
        }).then(() => {
            const target = editor.dataset.destination;
            delete editor.dataset.destination;
            if (target && projectRow(target)) move(selected.id, selected.from, target);
        });
    });

    $("#rename-dialog form").addEventListener("submit", event => {
        event.preventDefault();
        const title = event.target.elements.title.value.trim();
        if (!title) return report(new Error("Bitte gib einen Titel ein."));
        mutate("PATCH", `chats/${encodeURIComponent(selected.id)}`, { title }, () => notice("Chat umbenannt."));
    });

    function archive() {
        const { id, from, title } = selected;
        const chat = from !== undefined;
        const message = chat ? `Chat „${title}“ archivieren?` :
            `Projekt „${title}“ archivieren? Die Chats bleiben ohne Projekt erhalten. Die Projektanweisungen entfallen.`;
        if (!confirm(message)) return;
        mutate("POST", `${chat ? "chats" : "projects"}/${encodeURIComponent(id)}/archive`, {}, () => {
            if (chat && current() === id) return from ? `/ui/projects/${from}` : "/ui/chat";
            if (!chat && root.dataset.start === id) return "/ui/projects";
            notice(chat ? "Chat archiviert." : "Projekt archiviert. Chats bleiben erhalten.");
        });
    }

    function choose(mode, source = document) {
        picker.dataset.mode = mode;
        $("#picker-label").textContent = { search: "Projekte und Chats", move: "In Projekt verschieben", recover: "Ziel neu wählen" }[mode];
        picker.querySelector("[data-create]").hidden = mode !== "move";
        const matches = $("#matches");
        matches.replaceChildren();
        const names = new Map();
        function entry(title, label, href, id) {
            const li = document.createElement("li");
            const item = document.createElement(mode === "search" ? "a" : "button");
            item.className = "ws-link";
            item.textContent = title;
            if (mode === "search") item.href = href;
            else item.dataset.target = id;
            const context = document.createElement("small");
            context.textContent = label;
            context.className = "block px-2 text-zinc-600 dark:text-zinc-300";
            li.append(item, context);
            matches.append(li);
        }
        if (mode === "recover") {
            entry("Neuer Chat ohne Projekt", "Entwurf übernehmen, noch nicht senden", null, "free");
        }
        for (const link of source.querySelectorAll("[data-project-link]")) {
            const id = link.parentNode.dataset.drop;
            names.set(id, link.textContent);
            if (mode !== "move" || selected.from !== id) entry(link.textContent, "Projekt", link.href, id);
        }
        for (const link of source.querySelectorAll("#chat-list [data-chat-link]")) {
            const row = link.parentNode;
            if (mode === "search" || (mode === "recover" && row.dataset.chatItem === current())) {
                entry(link.textContent, `Chat · ${names.get(row.dataset.source) || "Ohne Projekt"}`, link.href, "current");
            }
        }
        const input = picker.querySelector("input");
        input.value = "";
        filter(input);
        show(picker);
    }

    async function recover(target) {
        let url = target === "current" ? chatUrl(current()) : `/ui/projects/${target}`;
        if (target === "free") {
            const response = await fetch("/ui/api/chats", {
                method: "POST",
                headers: { "X-CSRF-Token": getCookie("niles_csrf") },
            });
            url = response.headers.get("HX-Redirect");
            if (!response.ok || !url?.startsWith("/ui/chat?chat=")) {
                throw new Error("Freier Chat konnte nicht geöffnet werden. Bitte prüfe die Chatliste.");
            }
        }
        const page = await load(url);
        const body = page.querySelector(".ws-body");
        if (!body?.querySelector("#chat-form")) throw new Error("Ziel nicht verfügbar.");
        const form = $("#chat-form");
        form.elements.chat.value = body.querySelector("[name=chat]").value;
        $("#editor-context").replaceWith(body.querySelector("#editor-context"));
        body.querySelector("#chat-form").replaceWith(form);
        $(".ws-body").replaceWith(body);
        root.dataset.start = page.querySelector(".workspace").dataset.start;
        $("#ws-heading").replaceWith(page.getElementById("ws-heading"));
        $("#chat-list").replaceWith(page.getElementById("chat-list"));
        history.replaceState(null, "", url);
        document.title = page.title;
        htmx.process(body);
        renderAllMarkdown();
        convertTimestamps();
        scrollChat();
        picker.close();
        $("#send-error").textContent = "Ziel geändert. Bitte prüfe den Kontext und sende erneut.";
        $("#chat-input").focus();
    }

    document.addEventListener("click", event => {
        const b = event.target.closest("button");
        if (!b) return;
        const d = b.dataset;
        if ("profile" in d) show($("#profile"));
        if ("expand" in d) expand(b, b.ariaExpanded !== "true");
        if ("dismiss" in d) notice("");
        if ("undo" in d) undo?.();
        if ("close" in d) close(b.closest("dialog"));
        if ("search" in d) choose("search");
        if ("chatMenu" in d || "projectMenu" in d) menu(b);
        if ("create" in d) edit("", !!b.closest("#picker"));
        if ("edit" in d) edit(d.edit || selected.id);
        if ("move" in d) choose("move");
        if ("remove" in d) move(selected.id, selected.from, "");
        if ("archive" in d) archive();
        if ("rename" in d) {
            $("#rename-dialog input").value = selected.title;
            show($("#rename-dialog"));
            $("#rename-dialog input").select();
        }
        if ("pin" in d) mutate("POST", `projects/${selected.id}/pin`, { pinned: String(!selected.pinned) },
            () => notice(selected.pinned ? "Projekt losgelöst." : "Projekt angeheftet."));
        if ("recover" in d) load("/ui/projects").then(page => choose("recover", page)).catch(report);
        if ("target" in d) {
            if (picker.dataset.mode === "recover") {
                if (picker.ariaBusy === "true") return;
                picker.ariaBusy = "true";
                recover(d.target).catch(report).finally(() => picker.ariaBusy = "false");
            }
            else move(selected.id, selected.from, d.target);
        }
    });

    document.addEventListener("input", event => {
        if (event.target.matches("[data-filter]")) filter(event.target);
    });
    document.addEventListener("keydown", event => {
        if (event.key === "Escape" && !event.isComposing && $("dialog[open]")) {
            event.preventDefault();
            close($("dialog[open]"));
            return;
        }
        if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k" && !event.isComposing && !$("dialog[open]")) {
            event.preventDefault();
            choose("search");
        }
    });
    document.addEventListener("workspace:send", () => notice(""));
    document.addEventListener("workspace:sent", () => refresh().catch(report));
    document.addEventListener("dragstart", event => {
        if (!matchMedia("(pointer: fine)").matches) return;
        const row = event.target.closest("[data-chat-item]");
        if (!row) return;
        dragging = row.dataset;
        event.dataTransfer.effectAllowed = "move";
        event.dataTransfer.setData("text/plain", row.querySelector("a").textContent);
    });
    document.addEventListener("dragover", event => {
        if (!dragging) return;
        const target = event.target.closest("[data-drop]");
        $(".drop-target")?.classList.remove("drop-target");
        if (!target || target.dataset.drop === dragging.source) return;
        event.preventDefault();
        target.classList.add("drop-target");
    });
    document.addEventListener("drop", event => {
        if (!dragging) return;
        event.preventDefault();
        const target = event.target.closest("[data-drop]");
        if (target) move(dragging.chatItem, dragging.source, target.dataset.drop);
    });
    document.addEventListener("dragend", () => {
        dragging = null;
        $(".drop-target")?.classList.remove("drop-target");
    });
    document.addEventListener("click", event => {
        const link = event.target.closest('a[href$="#chat-input"]');
        if (link && link.pathname === location.pathname) {
            event.preventDefault();
            if ($("#chat-sidebar.is-open")) $("[data-sidebar-close]").click();
            $("#chat-input").focus();
        }
    });
    editor.addEventListener("cancel", event => {
        event.preventDefault();
        close(editor);
    });
    dates();
})();
