// Paths for renderIcon(). All symbols share its 24 × 24 viewBox and currentColor.
(() => {
  "use strict";
  const icons = {
    __proto__: null,
    chat: '<path d="M4.6 16.2A8.2 8.2 0 0 1 3 11.3C3 6.7 7 3 12 3s9 3.7 9 8.3-4 8.4-9 8.4c-1.1 0-2.3-.2-3.3-.6L3.5 21z"/><path d="M8 10h8m-8 4h5"/>',
    grid: '<rect x="3" y="3" width="7" height="7" rx="2"/><rect x="14" y="3" width="7" height="7" rx="2"/><rect x="3" y="14" width="7" height="7" rx="2"/><rect x="14" y="14" width="7" height="7" rx="2"/>',
    checklist: '<path d="m3 6 1.7 1.7L8 4.5M11.5 6H21M3 13l1.7 1.7L8 11.5m3.5 1.5H21M4.5 19.5h.1m6.9 0H21"/>',
    folder: '<path d="M21.5 17.8a2.2 2.2 0 0 1-2.2 2.2H4.7a2.2 2.2 0 0 1-2.2-2.2V6.2A2.2 2.2 0 0 1 4.7 4h4.5l2.6 2.8h7.5a2.2 2.2 0 0 1 2.2 2.2ZM3 10.5h18"/>',
    gear: '<path d="m10 2-.6 2.5-2 .9-2.3-.7L3 8.3l1.8 1.9v3.6L3 15.7l2.1 3.6 2.3-.7 2 .9.6 2.5h4l.6-2.5 2-.9 2.3.7 2.1-3.6-1.8-1.9v-3.6L21 8.3l-2.1-3.6-2.3.7-2-.9L14 2Z"/><circle cx="12" cy="12" r="3.2"/>',
    search: '<circle cx="10.5" cy="10.5" r="7.5"/><path d="m16 16 5 5"/>',
    plus: '<path d="M12 4v16M4 12h16"/>',
    minus: '<path d="M4 12h16"/>',
    close: '<path d="m6 6 12 12M18 6 6 18"/>',
    check: '<path d="m4 12 5 5L20 6"/>',
    refresh: '<path d="M20.5 9A8.8 8.8 0 0 0 5.6 6L3.5 8.5m0-5v5h5m-5 6.5a8.8 8.8 0 0 0 14.9 3l2.1-2.5m0 5v-5h-5"/>',
    back: '<path d="M20 12H4m7-7-7 7 7 7"/>',
    down: '<path d="M12 4v16m-7-7 7 7 7-7"/>',
    chevron: '<path d="m6 9 6 6 6-6"/>',
    chevrons: '<path d="M7 9 12 4l5 5M7 15l5 5 5-5"/>',
    copy: '<rect x="8" y="8" width="13" height="13" rx="3"/><path d="M16 5.5A2.5 2.5 0 0 0 13.5 3H6a3 3 0 0 0-3 3v7.5A2.5 2.5 0 0 0 5.5 16"/>',
    launch: '<path d="M19 13v5a3 3 0 0 1-3 3H6a3 3 0 0 1-3-3V8a3 3 0 0 1 3-3h5m4-2h6v6M10 14 21 3"/>',
    link: '<path d="m9 15 6-6m-4-3 1.7-1.7a5 5 0 0 1 7 7L18 13m-5 5-1.7 1.7a5 5 0 0 1-7-7L6 11"/>',

    // Work modes and files
    movie: '<rect x="2.5" y="4" width="19" height="16" rx="2.5"/><path d="M3 10h18M9 4l-4 6m10-6-4 6m10-6-4 6"/>',
    pen: '<path d="M4 15.7 16 3.6a2.9 2.9 0 0 1 4.1 4.1L8 19.8 3 21ZM14 5.6l4.1 4.1M4 15.7l4 4.1"/>',
    chart: '<path d="M3 4v14a2 2 0 0 0 2 2h16M8 15v-5m6 5V4m6 11V8"/>',
    audio: '<path d="M3 10v4M7.5 6v12M12 3v18m4.5-14v10m4.5-7v4"/>',
    terminal: '<rect x="2.5" y="4" width="19" height="16" rx="3"/><path d="m7 9 3 3-3 3m6 0h4"/>',
    layers: '<path d="m12 2.5 9.5 5-9.5 5-9.5-5zM2.5 12l9.5 5 9.5-5m-19 4.5 9.5 5 9.5-5"/>',
    camera: '<path d="M4.6 6.8h2.8l1.4-2.4c.3-.5.8-.7 1.3-.7h3.8c.5 0 .95.2 1.25.7l1.45 2.4h2.8a2.35 2.35 0 0 1 2.35 2.35v8.55A2.35 2.35 0 0 1 19.4 20H4.6a2.35 2.35 0 0 1-2.35-2.3V9.15A2.35 2.35 0 0 1 4.6 6.8Z"/><circle cx="12" cy="13" r="4.3"/><path d="M18.4 9.9h.1"/>',
    image: '<rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="m3.5 18 4.5-4.5 3.5 3.5m-2 2 7.5-7.5 4 4"/>',
    file: '<path d="M13.5 2.5H7A2.5 2.5 0 0 0 4.5 5v14A2.5 2.5 0 0 0 7 21.5h10a2.5 2.5 0 0 0 2.5-2.5V8.5zM13.5 3v5.5H19M8.5 13h7m-7 4h4"/>',
    pointer: '<path d="m4 3 16.5 7.4-6.5 2 6.5 6.5-2.6 2.6-6.5-6.5-2 6.5z"/>',
    globe: '<circle cx="12" cy="12" r="9.5"/><ellipse cx="12" cy="12" rx="4" ry="9.5"/><path d="M3 12h18"/>',
    book: '<path d="M12 6Q8 3 2.5 4.5v14Q8 17 12 20q4-3 9.5-1.5v-14Q16 3 12 6v14"/>',
    code: '<path d="m7 7-5 5 5 5M17 7l5 5-5 5M14 4l-4 16"/>',
    hash: '<path d="M3 9h18M3 15h18M10 3 7 21M17 3l-3 18"/>',

    // Tools
    keyboard: '<rect x="2" y="5" width="20" height="14" rx="3"/><path d="M6 10h.1m3.9 0h.1m3.9 0h.1m3.9 0h.1M7 14.5h10"/>',
    eye: '<path d="M2 12q10-13.5 20 0-10 13.5-20 0Z"/><circle cx="12" cy="12" r="2.6"/>',
    clock: '<circle cx="12" cy="12" r="9.5"/><path d="M12 6.5V12l3.5 2"/>',
    play: '<path d="M6.5 5.3a1.4 1.4 0 0 1 2.1-1.2l11 6.7a1.4 1.4 0 0 1 0 2.4l-11 6.7a1.4 1.4 0 0 1-2.1-1.2Z"/>',
    volume: '<path d="M11 5 6 9H3v6h3l5 4zM15 9a4.2 4.2 0 0 1 0 6m3-9a8.5 8.5 0 0 1 0 12"/>',
    mute: '<path d="M11 5 6 9H3v6h3l5 4zM16 9.5l5 5m0-5-5 5"/>',
    pause: '<rect x="6" y="5" width="4" height="14" rx="1"/><rect x="14" y="5" width="4" height="14" rx="1"/>',
    cpu: '<rect x="5" y="5" width="14" height="14" rx="3"/><rect x="9" y="9" width="6" height="6" rx="1"/><path d="M9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3"/>'
  };
  // Some callers provide the tool name instead of its display icon.
  const tools = {
    search: ["web_search", "fs_glob", "fs_grep"], file: ["doc_read", "doc_create", "fs_read", "fs_write"],
    chart: ["data_profile", "data_report"], hash: ["calc", "engineering_calc"], terminal: ["bash"],
    audio: ["audio_speech", "audio_mix", "audio_transcribe", "song_gen", "voice_over", "music_gen", "sfx_gen"],
    image: ["image_gen", "image_edit", "image_process", "design_compose"], movie: ["video_make", "video_gen"],
    layers: ["work_mode", "cad_build"], folder: ["work_project", "fs_list", "phone_send"], eye: ["work_deliver", "image_inspect", "browser"]
  };
  for (const [icon, names] of Object.entries(tools)) {
    for (const name of names) icons[name] = icons[icon];
  }
  window.eraIcons = Object.freeze(icons);

  // The legacy mode names "code" and "grid" still mean code and apps in tool cards.
  const modes = {__proto__: null, video:"movie", texts:"pen", analyst:"chart", audio:"audio"};
  window.eraModeIcon = mode => modes[mode.id] || mode.icon;
})();
