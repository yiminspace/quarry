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
      if (!preview || !previewButton) return;
      previewTheme = theme;
      preview.src = preview.dataset[theme];
      previewButton.textContent = theme === "light" ? previewButton.dataset.darkLabel : previewButton.dataset.lightLabel;
    }

    function showDefaultScreenshots() {
      const theme = root.dataset.theme === "light" ? "light" : "dark";
      if (heroShot && preview) {
        heroShot.src = (heroShot.dataset && heroShot.dataset[theme]) || preview.dataset[theme];
      }
      showPreview(opposite(theme));
    }

    function updateLabel() {
      if (!button) return;
      const label = root.dataset.theme === "light" ? button.dataset.darkLabel : button.dataset.lightLabel;
      button.setAttribute("aria-label", label);
      button.title = label;
    }

    updateLabel();
    showDefaultScreenshots();
    if (previewButton) {
      previewButton.hidden = false;
      previewButton.addEventListener("click", () => showPreview(opposite(previewTheme)));
    }
    if (button) {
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
    }

    // Hero interactive showcase tabs (GUI / CLI / MCP)
    const tabs = document.querySelectorAll("[data-showcase-tab]");
    const panes = document.querySelectorAll("[data-showcase-pane]");
    tabs.forEach((tab) => {
      tab.addEventListener("click", () => {
        const target = tab.getAttribute("data-showcase-tab");
        tabs.forEach((item) => {
          const active = item === tab;
          item.setAttribute("aria-selected", active ? "true" : "false");
          item.classList.toggle("is-active", active);
        });
        panes.forEach((pane) => {
          pane.hidden = pane.getAttribute("data-showcase-pane") !== target;
        });
      });
    });

    // Subtle pointer-tracking copper border spotlight on feature cards
    const spotCards = document.querySelectorAll(".spot-card");
    if (spotCards.length && window.matchMedia("(pointer: fine)").matches) {
      document.addEventListener("pointermove", (event) => {
        spotCards.forEach((card) => {
          const rect = card.getBoundingClientRect();
          card.style.setProperty("--mx", `${event.clientX - rect.left}px`);
          card.style.setProperty("--my", `${event.clientY - rect.top}px`);
        });
      }, { passive: true });
    }
  });
})();
