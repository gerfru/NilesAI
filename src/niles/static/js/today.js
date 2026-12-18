// Keep transport failures local to the section and preserve already loaded pages.
const overview = document.querySelector(".today-overview");
const calendar = document.querySelector("#today-calendar");
const notice = overview.querySelector("[data-refresh-notice]");
setTimeout(() => { notice.hidden = false; }, Number(overview.dataset.headingSeconds) * 1000);

let refreshTimer;
calendar.addEventListener("htmx:afterSwap", () => {
    clearTimeout(refreshTimer);
    const clock = calendar.querySelector("[data-calendar-seconds]");
    if (!clock) return;
    refreshTimer = setTimeout(() => {
        if (clock.dataset.page !== "1" || calendar.matches(":focus-within") ||
            calendar.querySelector("details[open]") || !notice.hidden) {
            notice.hidden = false;
        } else {
            window.htmx.trigger(calendar, "refreshToday");
        }
    }, Number(clock.dataset.calendarSeconds) * 1000);
});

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
