/*
 * Applies the saved colour theme before first paint (loaded synchronously in <head>).
 * Saved choice wins; otherwise follow prefers-color-scheme; default light.
 */
(function () {
    var theme = 'light';
    try {
        var saved = window.localStorage.getItem('ae-theme');
        if (saved === 'light' || saved === 'dark') {
            theme = saved;
        } else if (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) {
            theme = 'dark';
        }
    } catch (e) {
        // localStorage can be blocked (privacy mode); keep the default.
    }
    document.documentElement.setAttribute('data-bs-theme', theme);
})();
