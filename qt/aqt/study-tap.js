// Register on the study document so that empty space and rendered card text behave alike.
function installStudyTaps(perform) {
    const controls =
        "a[href],button,input,textarea,select,label,summary,audio,video,canvas,[onclick],[role=button],[role=link],[contenteditable]:not([contenteditable=false]),[tabindex]:not([tabindex='-1'])";
    const face = () => document.querySelector("[data-donkie-face]")?.dataset.donkieFace;
    let start;
    document.addEventListener("pointerdown", (event) => {
        start = event.isPrimary && event.button === 0
            ? { id: event.pointerId, x: event.clientX, y: event.clientY, face: face() }
            : undefined;
    }, true);
    document.addEventListener("pointermove", (event) => {
        if (start && event.pointerId === start.id && Math.hypot(event.clientX - start.x, event.clientY - start.y) > 8) {
            start = undefined;
        }
    }, true);
    document.addEventListener("pointercancel", () => {
        start = undefined;
    }, true);
    document.addEventListener("scroll", () => {
        start = undefined;
    }, true);
    document.addEventListener("click", (event) => {
        const tap = start;
        start = undefined;
        if (
            !tap?.face || tap.face !== face() || !event.isTrusted || event.defaultPrevented || !event.detail
            || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey
            || event.composedPath().some((el) => el instanceof Element && el.matches(controls))
            || window.getSelection()?.isCollapsed === false
        ) {
            return;
        }
        const viewport = window.visualViewport;
        const middle = viewport ? viewport.offsetLeft + viewport.width / 2 : window.innerWidth / 2;
        perform(tap.face, event.clientX >= middle);
    });
}
