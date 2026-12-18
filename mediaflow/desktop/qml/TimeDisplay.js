.pragma library

function format(frame, numerator, denominator) {
    if (!(numerator > 0) || !(denominator > 0))
        return "--:--:--";
    const totalSeconds = Math.floor(Math.max(0, Number(frame)) * denominator / numerator);
    function pad(value) { return String(value).padStart(2, "0"); }
    return pad(Math.floor(totalSeconds / 3600)) + ":"
        + pad(Math.floor(totalSeconds / 60) % 60) + ":" + pad(totalSeconds % 60);
}
