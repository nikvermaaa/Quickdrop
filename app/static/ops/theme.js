(() => {
    const key = 'quickdrop-theme';
    const systemTheme = matchMedia('(prefers-color-scheme: dark)');
    let preference;
    try {
        preference = localStorage.getItem(key);
    } catch {
        // The toggle still works when browser storage is unavailable.
    }

    function applyTheme() {
        const dark = preference === 'dark' || (preference !== 'light' && systemTheme.matches);
        document.documentElement.dataset.theme = dark ? 'dark' : 'light';
        document.getElementById('theme-toggle')?.setAttribute('aria-pressed', String(dark));
        document.dispatchEvent(new Event('quickdrop:theme-change'));
    }

    applyTheme();
    systemTheme.addEventListener('change', applyTheme);

    document.addEventListener('DOMContentLoaded', () => {
        const toggle = document.getElementById('theme-toggle');
        toggle.setAttribute('aria-pressed', String(document.documentElement.dataset.theme === 'dark'));
        toggle.hidden = false;
        toggle.addEventListener('click', () => {
            preference = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
            try {
                localStorage.setItem(key, preference);
            } catch {
                // Keep the selection for this page if it cannot be saved.
            }
            applyTheme();
        });
    }, { once: true });
})();
