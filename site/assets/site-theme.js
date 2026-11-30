(() => {
  const root = document.documentElement;
  const storageKey = "quarry-site-theme";

  // Restore the preference before paint. Storage may be blocked by the browser.
  try {
    if (localStorage.getItem(storageKey) === "light") {
      root.dataset.theme = "light";
    }
  } catch {}

  document.addEventListener("DOMContentLoaded", () => {
    const button = document.querySelector(".theme-toggle");
    const heroShot = document.querySelector(".shot-hero");
    const preview = document.getElementById("guiShot");
    const previewButton = document.getElementById("shotTheme");
    let previewTheme;

    function opposite(theme) {
      return theme === "light" ? "dark" : "light";
    }

    function showPreview(theme) {
      previewTheme = theme;
      preview.src = preview.dataset[theme];
      previewButton.textContent = theme === "light" ? previewButton.dataset.darkLabel : previewButton.dataset.lightLabel;
    }

    function showDefaultScreenshots() {
      const theme = root.dataset.theme || "dark";
      heroShot.src = preview.dataset[theme];
      showPreview(opposite(theme));
    }

    function updateLabel() {
      const label = root.dataset.theme === "light" ? button.dataset.darkLabel : button.dataset.lightLabel;
      button.setAttribute("aria-label", label);
      button.title = label;
    }

    updateLabel();
    showDefaultScreenshots();
    previewButton.hidden = false;
    previewButton.addEventListener("click", () => showPreview(opposite(previewTheme)));
    button.hidden = false;
    button.addEventListener("click", () => {
      const theme = opposite(root.dataset.theme);
      root.dataset.theme = theme;
      updateLabel();
      showDefaultScreenshots();
      try {
        localStorage.setItem(storageKey, theme);
      } catch {}
    });
  });
})();
