(() => {
  // Respect the site-wide passcode lock set on the main page
  try {
    if (localStorage.getItem('omni_passcode') && sessionStorage.getItem('omni_unlocked') !== 'true') {
      window.location.replace('/');
      return;
    }
  } catch (e) {}

  const $ = (id) => document.getElementById(id);
  const frame = $('frame');
  const startPage = $('startPage');
  const addressForm = $('addressForm');
  const addressInput = $('addressInput');
  const backBtn = $('backBtn');
  const forwardBtn = $('forwardBtn');
  const reloadBtn = $('reloadBtn');
  const homeBtn = $('homeBtn');
  const downloadBtn = $('downloadBtn');
  const newSessionBtn = $('newSessionBtn');
  const exitSelect = $('exitSelect');
  const statusText = $('statusText');
  const statusDot = $('statusDot');
  const loadBar = $('loadBar');

  const QUICK_LINKS = [
    { label: 'Bing', url: 'https://www.bing.com/', icon: 'search' },
    { label: 'Wikipedia', url: 'https://en.wikipedia.org/', icon: 'book-open' },
    { label: 'YouTube', url: 'https://www.youtube.com/', icon: 'youtube' },
    { label: 'Reddit', url: 'https://old.reddit.com/', icon: 'message-square' },
    { label: 'Hacker News', url: 'https://news.ycombinator.com/', icon: 'newspaper' },
    { label: 'What is my IP', url: 'https://ipwho.is/', icon: 'map-pin' },
  ];
  // Google and DuckDuckGo show robot checks to server IPs; Bing serves results normally.
  const SEARCH_URL = 'https://www.bing.com/search?q=';

  let token = null;
  let prefix = null;
  let currentUrl = null;
  let backDepth = 0;      // how many entries we can go back inside the iframe
  let forwardDepth = 0;
  let pendingHistoryMove = 0;

  function icons() { if (window.lucide) lucide.createIcons(); }

  // ---- Session management -------------------------------------------------
  function storedExit() {
    try { return localStorage.getItem('omni_vpn_exit') || 'direct'; } catch (e) { return 'direct'; }
  }

  async function createSession(exitId) {
    const res = await fetch('/vpn/api/session', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ exit: exitId }),
    });
    if (!res.ok) throw new Error('Could not start a secure session');
    const data = await res.json();
    token = data.token;
    prefix = data.prefix;
    try { sessionStorage.setItem('omni_vpn_token', token); } catch (e) {}
  }

  async function ensureSession() {
    if (token) {
      const info = await fetch(`/vpn/api/session/${token}`).then(r => (r.ok ? r.json() : null)).catch(() => null);
      if (info && info.exit === (exitSelect.value || 'direct')) return;
    }
    await createSession(exitSelect.value || 'direct');
  }

  async function loadExits() {
    const exits = await fetch('/vpn/api/exits').then(r => r.json()).catch(() => [{ id: 'direct', label: 'Server location' }]);
    const wanted = storedExit();
    exitSelect.innerHTML = '';
    exits.forEach(e => {
      const opt = document.createElement('option');
      opt.value = e.id;
      opt.textContent = e.label;
      exitSelect.appendChild(opt);
    });
    exitSelect.value = exits.some(e => e.id === wanted) ? wanted : 'direct';
    exitSelect.disabled = exits.length < 2;
    exitSelect.title = exits.length < 2 ? 'Add more locations with the VPN_EXITS setting on the server' : 'Exit location';
  }

  async function refreshIpInfo() {
    statusText.textContent = 'Connecting…';
    statusDot.className = 'w-2 h-2 rounded-full bg-amber-400 shrink-0';
    try {
      const info = await fetch(`/vpn/api/ip?exit=${encodeURIComponent(exitSelect.value)}`).then(r => r.json());
      if (!info.ip) throw new Error(info.error || 'unknown');
      const place = [info.city, info.country].filter(Boolean).join(', ');
      statusText.textContent = `Protected · ${info.country_code || place}`;
      $('ipValue').textContent = info.ip;
      $('locValue').textContent = `${info.flag ? info.flag + ' ' : ''}${place || '—'}`;
      $('ispValue').textContent = info.isp || '—';
      statusText.parentElement.title = `Websites see ${info.ip} (${place})`;
    } catch (e) {
      statusText.textContent = 'Protected';
      $('ipValue').textContent = 'Hidden';
      $('locValue').textContent = '—';
      $('ispValue').textContent = '—';
    }
    statusDot.className = 'w-2 h-2 rounded-full bg-emerald-400 pulse-dot shrink-0';
  }

  // ---- Navigation --------------------------------------------------------
  function toTargetUrl(input) {
    const s = input.trim();
    if (!s) return null;
    if (/^https?:\/\//i.test(s)) return s;
    // Looks like a domain (has a dot, no spaces) -> treat as URL
    if (!/\s/.test(s) && /^[^\s\/]+\.[a-z]{2,}(?::\d+)?(\/.*)?$/i.test(s)) return 'https://' + s;
    return SEARCH_URL + encodeURIComponent(s);
  }

  function setLoading(on) {
    loadBar.classList.toggle('hidden', !on);
  }

  function updateButtons() {
    backBtn.disabled = backDepth <= 0 && frame.classList.contains('hidden');
    forwardBtn.disabled = forwardDepth <= 0;
    downloadBtn.disabled = !currentUrl;
  }

  function showStart() {
    frame.classList.add('hidden');
    frame.src = 'about:blank';
    startPage.classList.remove('hidden');
    currentUrl = null;
    addressInput.value = '';
    backDepth = 0;
    forwardDepth = 0;
    document.title = 'Secure Browser - OmniDownloader';
    updateButtons();
  }

  async function navigate(url) {
    const target = toTargetUrl(url);
    if (!target) return;
    await ensureSession();
    startPage.classList.add('hidden');
    frame.classList.remove('hidden');
    setLoading(true);
    if (currentUrl) backDepth++;
    forwardDepth = 0;
    currentUrl = target;
    addressInput.value = target;
    frame.src = prefix + target;
    updateButtons();
  }

  // The shim inside each proxied page reports its real URL and title
  window.addEventListener('message', (e) => {
    if (e.source !== frame.contentWindow) return;
    const d = e.data;
    if (!d || d.__omniVpn !== true || d.type !== 'nav' || !d.url) return;
    if (d.url !== currentUrl) {
      if (pendingHistoryMove) {
        pendingHistoryMove = 0;
      } else if (currentUrl && !frame.dataset.directNav) {
        backDepth++;
        forwardDepth = 0;
      }
      currentUrl = d.url;
    }
    delete frame.dataset.directNav;
    if (document.activeElement !== addressInput) addressInput.value = d.url;
    document.title = (d.title ? d.title + ' · ' : '') + 'Secure Browser';
    updateButtons();
  });

  frame.addEventListener('load', () => {
    setLoading(false);
    updateButtons();
  });

  addressForm.addEventListener('submit', (e) => {
    e.preventDefault();
    addressInput.blur();
    frame.dataset.directNav = '1';
    navigate(addressInput.value);
  });

  addressInput.addEventListener('focus', () => addressInput.select());

  backBtn.addEventListener('click', () => {
    if (backDepth > 0) {
      backDepth--;
      forwardDepth++;
      pendingHistoryMove = -1;
      setLoading(true);
      history.back();     // iframe navigations share the tab's joint session history
    } else {
      showStart();
    }
    updateButtons();
  });

  forwardBtn.addEventListener('click', () => {
    if (forwardDepth <= 0) return;
    forwardDepth--;
    backDepth++;
    pendingHistoryMove = 1;
    setLoading(true);
    history.forward();
    updateButtons();
  });

  reloadBtn.addEventListener('click', () => {
    if (!currentUrl) return;
    setLoading(true);
    frame.dataset.directNav = '1';
    frame.src = prefix + currentUrl;
  });

  homeBtn.addEventListener('click', showStart);

  downloadBtn.addEventListener('click', () => {
    if (currentUrl) window.open('/?url=' + encodeURIComponent(currentUrl), '_blank', 'noopener');
  });

  newSessionBtn.addEventListener('click', async () => {
    await createSession(exitSelect.value);
    if (currentUrl) {
      frame.dataset.directNav = '1';
      frame.src = prefix + currentUrl;
      setLoading(true);
    }
    statusText.textContent = 'New identity ✓';
    setTimeout(refreshIpInfo, 1200);
  });

  exitSelect.addEventListener('change', async () => {
    try { localStorage.setItem('omni_vpn_exit', exitSelect.value); } catch (e) {}
    await createSession(exitSelect.value);
    await refreshIpInfo();
    if (currentUrl) {
      frame.dataset.directNav = '1';
      frame.src = prefix + currentUrl;
      setLoading(true);
    }
  });

  // ---- Start page --------------------------------------------------------
  const quick = $('quickLinks');
  QUICK_LINKS.forEach(link => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'flex flex-col items-center gap-2 p-3 rounded-xl bg-slate-900/70 border border-slate-800 hover:border-emerald-500/40 hover:bg-slate-800/70 transition-all text-[11px] text-slate-300';
    b.innerHTML = `<i data-lucide="${link.icon}" class="w-5 h-5 text-emerald-400"></i><span class="truncate max-w-full">${link.label}</span>`;
    b.addEventListener('click', () => { frame.dataset.directNav = '1'; navigate(link.url); });
    quick.appendChild(b);
  });

  // ---- Boot --------------------------------------------------------------
  (async () => {
    icons();
    await loadExits();
    try {
      const saved = sessionStorage.getItem('omni_vpn_token');
      if (saved) token = saved, prefix = `/vpn/s/${saved}/`;
    } catch (e) {}
    await ensureSession().catch(() => { statusText.textContent = 'Offline'; });
    refreshIpInfo();
    const initial = new URLSearchParams(location.search).get('url');
    if (initial) navigate(initial);
    updateButtons();
  })();
})();
