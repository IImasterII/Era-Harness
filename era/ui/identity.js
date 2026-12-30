/* Common desktop/phone presets. Custom palettes only accept four opaque RGB colours. */
(() => {
  "use strict";
  const PALETTES = {
    ice:     {background:"#ffffff", surface:"#ffffff", text:"#202124", accent:"#292b2e"},
    copper:  {background:"#f8f8f6", surface:"#fefefd", text:"#272727", accent:"#393939"},
    emerald: {background:"#f0f1f2", surface:"#fafafa", text:"#242629", accent:"#34373a"}
  };
  const COLOR_KEYS = ["background", "surface", "text", "accent"];
  const rgb = hex => [1,3,5].map(i => parseInt(hex.slice(i, i+2), 16));
  function validAppearance(value) {
    return value && typeof value === "object"
      && (value.preset === "custom" || Object.prototype.hasOwnProperty.call(PALETTES, value.preset))
      && value.colors && COLOR_KEYS.every(key =>
        typeof value.colors[key] === "string" && /^#[0-9a-f]{6}$/i.test(value.colors[key]));
  }
  function contrast(hex) {
    const c = rgb(hex).map(v => v/255).map(v => v <= .04045 ? v/12.92 : ((v+.055)/1.055)**2.4);
    return c[0]*.2126 + c[1]*.7152 + c[2]*.0722 > .18 ? "#17191b" : "#ffffff";
  }
  window.eraIdentity = {PALETTES, COLOR_KEYS, validAppearance, contrast, rgb};
})();
