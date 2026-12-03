// StreamingHub listing badges — overlays a small status badge on streamer thumbnails
// so you can see who is recording / tracked without opening the tab.
// Data comes from the background worker (single cached /streamers call).
(() => {
  const host = location.hostname.replace('www.', '');
  let site = null;
  if (host.includes('twitch.tv'))      site = 'twitch';
  else if (host.includes('kick.com'))  site = 'kick';
  else if (host.includes('youtube.com')) site = 'youtube';
  if (!site) return;

  // Path roots that are site chrome rather than a channel. Twitch and Kick put
  // channels at the URL root, so anything in this list must never be treated
  // as a streamer name.
  const SKIP = ['directory', 'videos', 'settings', 'subscriptions', 'wallet',
                'friends', 'inventory', 'drops', 'downloads', 'store', 'turbo',
                'moderator', 'popout', 'u', 'p', 'team', 'search', 'login',
                'signup', 'browse', 'categories', 'following', 'messages',
                'clips', 'feed', 'results', 'playlist', 'watch', 'shorts',
                'account', 'premium', 'gaming', 'about'];

  // name → streamer entry for this site; null until the first response arrives
  let known = null;

  const STYLE = `
    .shub-badge {
      position: absolute; top: 4px; left: 4px; z-index: 2147483000;
      padding: 1px 5px; border-radius: 3px; pointer-events: none;
      font: bold 10px/14px Arial, sans-serif; color: #fff;
      box-shadow: 0 1px 2px rgba(0,0,0,.55);
    }
    .shub-rec    { background: #d32f2f; }
    .shub-lnkrec { background: #ff8f00; }
    .shub-on     { background: #2e7d32; }
    .shub-idle   { background: #546e7a; }
    .shub-saved  { background: #1565c0; }
    @keyframes shub-pulse { 50% { opacity: .45; } }
    .shub-rec, .shub-lnkrec { animation: shub-pulse 1.2s ease-in-out infinite; }
  `;
  const styleEl = document.createElement('style');
  styleEl.textContent = STYLE;
  document.documentElement.appendChild(styleEl);

  // Streamer name from a card link href.
  //   Twitch / Kick — the channel lives at the URL root: /<name>
  //   YouTube       — /@handle, /channel/UC..., /c/name, /user/name
  // YouTube handles and channel ids are case-sensitive, so only Twitch and
  // Kick logins get lowercased.
  function nameFromHref(href) {
    let u;
    try { u = new URL(href, location.href); } catch { return null; }
    if (!u.hostname.replace('www.', '').includes(host)) return null;
    const segs = u.pathname.split('/').filter(Boolean);
    let name;
    if (site === 'youtube') {
      if (!segs.length) return null;
      if (segs[0].startsWith('@')) name = segs[0].slice(1);
      else if ((segs[0] === 'channel' || segs[0] === 'c' || segs[0] === 'user')
               && segs.length > 1) name = segs[1];
      else return null;
      if (!name || SKIP.includes(name.toLowerCase())) return null;
      if (!/^[A-Za-z0-9_.-]+$/.test(name)) return null;
      return name;
    }
    if (segs.length !== 1) return null;   // deep paths are never channel roots
    name = (segs[0] || '').toLowerCase();
    if (!name || SKIP.includes(name)) return null;
    if (!/^[a-z0-9_-]+$/.test(name)) return null;
    return name;
  }

  function badgeFor(m) {
    if (m.status === 'recording') return ['shub-rec',   'REC',
      `StreamingHub: recording ${m.name}`];
    if (m.linked_recording)       return ['shub-lnkrec', 'REC',
      `StreamingHub: already recording as ${m.linked_recording.name} on ${m.linked_recording.site}`];
    if (m.status === 'online')    return ['shub-on',    'ON',
      `StreamingHub: ${m.name} online (in Recorder)`];
    if (m.in_recorder)            return ['shub-idle',  'OFF',
      `StreamingHub: ${m.name} in Recorder (${m.status || 'idle'})`];
    return ['shub-saved', '★', `StreamingHub: ${m.name} in Watchlist`];
  }

  function sweep() {
    if (!known) return;
    for (const a of document.querySelectorAll('a[href]')) {
      const name = nameFromHref(a.getAttribute('href'));
      const m = name ? known.get(name) : null;
      let badge = a.querySelector(':scope > .shub-badge');
      if (!m) {
        if (badge) badge.remove();
        continue;
      }
      // Only badge links that look like cards (contain an image/preview);
      // plain text links (menus, chat mentions) stay clean.
      if (!badge && !a.querySelector('img, video, picture')) continue;
      if (!badge) {
        if (getComputedStyle(a).position === 'static') a.style.position = 'relative';
        badge = document.createElement('span');
        badge.className = 'shub-badge';
        a.appendChild(badge);
      }
      const [cls, text, title] = badgeFor(m);
      const want = `shub-badge ${cls}`;
      if (badge.className !== want) badge.className = want;
      if (badge.textContent !== text) badge.textContent = text;
      badge.title = title;   // pointer-events:none — shown via the card hover
      a.title = title;
    }
  }

  async function refresh() {
    let resp = null;
    try { resp = await browser.runtime.sendMessage({ type: 'streamers' }); } catch {}
    if (resp && resp.streamers) {
      known = new Map(resp.streamers.filter((m) => m.site === site)
                                 .map((m) => [m.name, m]));
    } else {
      known = null;                        // app down → drop stale badges
      document.querySelectorAll('.shub-badge').forEach((b) => b.remove());
    }
    sweep();
  }

  // Re-sweep when infinite scroll / SPA navigation adds cards (debounced).
  let debounce = null;
  new MutationObserver((muts) => {
    if (muts.every((mu) => [...mu.addedNodes].every(
        (n) => n.nodeType !== 1 || n.classList?.contains('shub-badge')))) return;
    clearTimeout(debounce);
    debounce = setTimeout(sweep, 500);
  }).observe(document.documentElement, { childList: true, subtree: true });

  refresh();
  setInterval(() => { if (document.visibilityState === 'visible') refresh(); }, 10000);
})();
