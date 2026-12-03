const API = 'http://localhost:5300';  // StreamingHub local control API

// Site match patterns — keep in sync with manifest host_permissions/content_scripts
const SITE_PATTERNS = [
  '*://*.twitch.tv/*',
  '*://kick.com/*',
  '*://*.kick.com/*',
  '*://*.youtube.com/*',
];

// ── API token ──────────────────────────────────────────────────────────────────
// Same shared secret the popup stores (StreamingHub Settings → Local API).
let TOKEN = '';
const tokenReady = browser.storage.local.get('apiToken')
  .then((st) => { TOKEN = (st && st.apiToken) || ''; })
  .catch(() => {});
browser.storage.onChanged.addListener((changes, area) => {
  if (area === 'local' && changes.apiToken) {
    TOKEN = changes.apiToken.newValue || '';
    refreshAll(true);
  }
});

function authHeaders() {
  return TOKEN ? { 'X-Api-Token': TOKEN } : {};
}

// ── URL → streamer info ───────────────────────────────────────────────────────────
// Same rules as the popup's extractStreamerInfo, but from a URL string so it can
// run in the worker (no page injection needed).
const SKIP = ['directory','videos','settings','subscriptions','wallet','friends',
   'inventory','drops','downloads','store','turbo','moderator','popout','u','p',
   'team','search','login','signup','browse','categories','following','messages',
   'clips','feed','results','playlist','watch','shorts','account','premium',
   'gaming','about'];

function modelFromUrl(urlStr) {
  let u;
  try { u = new URL(urlStr); } catch { return null; }
  const host = u.hostname.replace('www.', '');
  let site = null;
  if (host.includes('twitch.tv'))        site = 'twitch';
  else if (host.includes('kick.com'))    site = 'kick';
  else if (host.includes('youtube.com')) site = 'youtube';
  if (!site) return null;
  const segs = u.pathname.split('/').filter(Boolean);
  let name;
  if (site === 'youtube') {
    // /@handle, /channel/UC..., /c/name, /user/name. Handles and channel ids
    // are CASE-SENSITIVE, so unlike the other two they are not lowercased.
    if (!segs.length) return null;
    if (segs[0].startsWith('@')) name = segs[0].slice(1);
    else if ((segs[0] === 'channel' || segs[0] === 'c' || segs[0] === 'user')
             && segs.length > 1) name = segs[1];
    else return null;
    if (!name || SKIP.includes(name.toLowerCase())) return null;
    return { name, site };
  }
  // Twitch and Kick put the channel at the URL root.
  name = segs[0] || '';
  if (!name || SKIP.includes(name.toLowerCase())) return null;
  return { name: name.toLowerCase(), site };
}

// ── /streamers cache ──────────────────────────────────────────────────────────────
// One bulk call feeds the toolbar badge, every tab and every content script;
// a short TTL keeps listing pages with dozens of thumbnails cheap.
const CACHE_MS = 5000;
let cache = { t: 0, data: null };

async function getStreamers(force) {
  if (!force && Date.now() - cache.t < CACHE_MS) return cache.data;
  await tokenReady;
  let data = null;
  try {
    const r = await fetch(`${API}/streamers`, {
      headers: authHeaders(), signal: AbortSignal.timeout(2000),
    });
    if (r.ok) {
      const j = await r.json();
      if (j && j.ok) data = j;
    }
  } catch {}
  cache = { t: Date.now(), data };
  return data;
}

function findStreamer(data, info) {
  if (!data || !info) return null;
  return data.streamers.find((m) => m.name === info.name && m.site === info.site) || null;
}

// ── Badges ─────────────────────────────────────────────────────────────────────
// Global badge (no tabId) = number of active recordings; per-tab overrides show
// the state of the streamer page in that tab. Non-streamer tabs fall back to global.

async function updateGlobalBadge(data) {
  const n = data ? data.recording : 0;
  try {
    await browser.action.setBadgeBackgroundColor({ color: '#d32f2f' });
    await browser.action.setBadgeText({ text: n > 0 ? String(n) : '' });
  } catch {}
}

async function updateTabBadge(tabId, url, data) {
  const m = findStreamer(data, modelFromUrl(url || ''));
  try {
    if (!m) {
      // Unknown streamer or non-streamer page — clear the override, global shows.
      await browser.action.setBadgeText({ tabId, text: null });
      await browser.action.setTitle({ tabId, title: null });
      return;
    }
    let text, color, state;
    if (m.status === 'recording')      { text = 'REC'; color = '#d32f2f'; state = 'recording'; }
    else if (m.linked_recording)       { text = 'REC'; color = '#ff8f00';
      state = `recording on ${m.linked_recording.site} as ${m.linked_recording.name}`; }
    else if (m.status === 'online')    { text = 'ON';  color = '#2e7d32'; state = 'online'; }
    else if (m.in_recorder)            { text = 'OFF'; color = '#546e7a'; state = m.status || 'idle'; }
    else                               { text = '★';   color = '#1565c0'; state = 'saved'; }
    await browser.action.setBadgeBackgroundColor({ tabId, color });
    await browser.action.setBadgeText({ tabId, text });
    await browser.action.setTitle({ tabId, title: `StreamingHub — ${m.name}: ${state}` });
  } catch {}
}

// Refresh the global badge + every open channel tab.
async function refreshAll(force) {
  const data = await getStreamers(force);
  await updateGlobalBadge(data);
  let tabs = [];
  try { tabs = await browser.tabs.query({ url: SITE_PATTERNS }); } catch {}
  for (const t of tabs) await updateTabBadge(t.id, t.url, data);
}

// ── Tab events ─────────────────────────────────────────────────────────────────

browser.tabs.onActivated.addListener(async ({ tabId }) => {
  let tab;
  try { tab = await browser.tabs.get(tabId); } catch { return; }
  const data = await getStreamers();
  await updateGlobalBadge(data);
  await updateTabBadge(tabId, tab.url, data);
});

browser.tabs.onUpdated.addListener(async (tabId, changeInfo, tab) => {
  // url covers SPA hash changes (MFC); status covers normal navigations.
  if (!changeInfo.url && changeInfo.status !== 'complete') return;
  if (!modelFromUrl(tab.url || '')) {
    try { await browser.action.setBadgeText({ tabId, text: null }); } catch {}
    return;
  }
  await updateTabBadge(tabId, tab.url, await getStreamers());
});

// ── Periodic refresh ───────────────────────────────────────────────────────────
// Catches recordings that start/stop while you're not interacting (auto-record,
// web UI actions). 30s is the MV3 alarm floor.
browser.alarms.create('streaminghub-poll', { periodInMinutes: 0.5 });
browser.alarms.onAlarm.addListener((a) => {
  if (a.name === 'streaminghub-poll') refreshAll(true);
});

// ── Messages (content scripts + popup) ─────────────────────────────────────────
browser.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg && msg.type === 'streamers') {
    getStreamers().then((data) => sendResponse({ streamers: data ? data.streamers : null }));
    return true;  // async response
  }
  if (msg && msg.type === 'refresh') {
    // Popup performed an action (add/start/stop) — resync badges right away.
    refreshAll(true);
  }
});

// ── Context menu: add streamers without opening the tab ───────────────────────────

function createMenus() {
  // browser.* is promise-based — removeAll takes no callback here.
  browser.contextMenus.removeAll().then(() => {
    browser.contextMenus.create({
      id: 'streaminghub-add-rec', title: 'Add to StreamingHub Recorder',
      contexts: ['link'], targetUrlPatterns: SITE_PATTERNS,
    });
    browser.contextMenus.create({
      id: 'streaminghub-add-saved', title: 'Add to StreamingHub Watchlist',
      contexts: ['link'], targetUrlPatterns: SITE_PATTERNS,
    });
  }).catch(() => {});
}

browser.contextMenus.onClicked.addListener(async (info) => {
  const m = modelFromUrl(info.linkUrl || '');
  if (!m) return;
  const target = info.menuItemId === 'streaminghub-add-saved' ? 'saved' : 'recorder';
  await tokenReady;
  try {
    await fetch(`${API}/add`, {
      method:  'POST',
      headers: Object.assign({ 'Content-Type': 'application/json' }, authHeaders()),
      body:    JSON.stringify({ name: m.name, site: m.site, target }),
      signal:  AbortSignal.timeout(3000),
    });
  } catch {}
  refreshAll(true);   // the listing badge appears on the next content sweep
});

// ── Startup ────────────────────────────────────────────────────────────────────
browser.runtime.onInstalled.addListener(() => { createMenus(); refreshAll(true); });
browser.runtime.onStartup.addListener(() => { createMenus(); refreshAll(true); });
