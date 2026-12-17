// Keep transport failures local to the section and preserve already loaded pages.
document.querySelectorAll(".today-sections section").forEach(section => {
    const alert = section.querySelector('[role="alert"]');
    const content = section.querySelector("[aria-live]");
    if (!window.htmx) {
        content.querySelector("p").textContent = "Automatisches Laden nicht verfügbar.";
        return;
    }
    section.addEventListener("htmx:afterRequest", event => {
        const failed = !event.detail.successful;
        alert.hidden = !failed;
        if (failed && event.detail.elt === content) content.replaceChildren();
    });
});
