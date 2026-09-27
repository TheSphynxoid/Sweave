// Vitest setup. jsdom provides localStorage + document; the
// theme switcher tests rely on both. Per-test cleanup wipes the
// persisted keys so order doesn't matter.

import { afterEach, beforeAll } from "vitest";

// jsdom has no ResizeObserver; the assistant-ui thread viewport
// (auto-scroll) and other layout-sensitive components need it.
//
// jsdom also has no *constructable* stylesheets: CSSStyleSheet exists
// (CSSOM) but has no replaceSync/replace, and adoptedStyleSheets is
// absent everywhere. @pierre/diffs' diff web component does
// `new CSSStyleSheet(); sheet.replaceSync(css)` +
// `shadow.adoptedStyleSheets = [sheet]`, which threw an unhandled
// TypeError after its test finished — vitest exits 1 on an unhandled
// error even with every test green, so this failed the repo-wide gate.
beforeAll(() => {
  const g = globalThis as unknown as Record<string, unknown>;
  if (!g.ResizeObserver) {
    g.ResizeObserver = class {
      observe(): void {}
      unobserve(): void {}
      disconnect(): void {}
    };
  }
  if (typeof CSSStyleSheet !== "undefined" && !CSSStyleSheet.prototype.replaceSync) {
    CSSStyleSheet.prototype.replaceSync = function replaceSync(cssText: string) {
      (this as unknown as { __cssText?: string }).__cssText = cssText;
    };
    CSSStyleSheet.prototype.replace = function replace(cssText: string) {
      this.replaceSync(cssText);
      return Promise.resolve(this);
    };
  }
  if (typeof ShadowRoot !== "undefined" && !("adoptedStyleSheets" in ShadowRoot.prototype)) {
    Object.defineProperty(ShadowRoot.prototype, "adoptedStyleSheets", {
      configurable: true,
      get: () => [],
      set: () => {},
    });
  }
});

afterEach(() => {
  try {
    window.localStorage.removeItem("sweave.theme.preset");
    window.localStorage.removeItem("sweave.theme.custom");
  } catch {
    // ignore
  }
  // Remove any theme <style> element we appended.
  const el = document.getElementById("sweave-theme-vars");
  if (el) el.remove();
  // Reset the data attribute + dark class on :root.
  document.documentElement.removeAttribute("data-theme");
  document.documentElement.classList.remove("dark");
  document.documentElement.style.colorScheme = "";
});
