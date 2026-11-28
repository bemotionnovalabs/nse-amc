(function () {
  var listEl = document.getElementById('nse-bell-list');
  if (!listEl) return;

  var dotEl = document.getElementById('nse-bell-dot');
  var sidebarBadgeEl = document.getElementById('nse-ops-sidebar-unread');
  var lastSeenId = parseInt(listEl.getAttribute('data-latest-id') || '0', 10) || 0;
  var fallbackUrl = listEl.getAttribute('data-fallback-url') || '/portal/notifications';
  var inFlight = false;

  function showToast(item) {
    var existing = document.getElementById('nse-live-toast');
    if (existing) existing.remove();

    var toast = document.createElement('div');
    toast.id = 'nse-live-toast';
    toast.style.cssText = 'position:fixed;right:18px;bottom:18px;z-index:9999;max-width:340px;background:#0e1228;color:#fff;border-radius:14px;padding:14px 16px;box-shadow:0 16px 40px -10px rgba(0,0,0,.4);border:1px solid rgba(255,255,255,.14);font-family:inherit;';

    var header = document.createElement('div');
    header.style.cssText = 'display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:4px;';

    var tag = document.createElement('span');
    tag.style.cssText = 'font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.05em;color:#fbbf24;';
    tag.textContent = 'New Notification';

    var closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.textContent = '×';
    closeBtn.style.cssText = 'background:none;border:none;color:rgba(255,255,255,.7);font-size:16px;line-height:1;cursor:pointer;padding:0 2px;';
    closeBtn.onclick = function () { toast.remove(); };

    header.appendChild(tag);
    header.appendChild(closeBtn);
    toast.appendChild(header);

    var title = document.createElement('div');
    title.style.cssText = 'font-size:13px;font-weight:700;line-height:1.35;';
    title.textContent = item.title || 'Update';
    toast.appendChild(title);

    if (item.body) {
      var body = document.createElement('div');
      body.style.cssText = 'font-size:12px;color:rgba(255,255,255,.78);margin-top:4px;line-height:1.4;';
      body.textContent = item.body;
      toast.appendChild(body);
    }

    var actions = document.createElement('div');
    actions.style.cssText = 'display:flex;align-items:center;gap:8px;margin-top:10px;';

    var openLink = document.createElement('a');
    openLink.href = item.link || fallbackUrl;
    openLink.textContent = 'Open →';
    openLink.style.cssText = 'font-size:12px;font-weight:700;background:#f59e0b;color:#18181b;padding:5px 11px;border-radius:8px;text-decoration:none;';
    actions.appendChild(openLink);

    var refreshBtn = document.createElement('button');
    refreshBtn.type = 'button';
    refreshBtn.textContent = 'Refresh Page';
    refreshBtn.style.cssText = 'font-size:11.5px;font-weight:600;background:rgba(255,255,255,.12);color:#fff;border:none;padding:5px 10px;border-radius:8px;cursor:pointer;';
    refreshBtn.onclick = function () { window.location.reload(); };
    actions.appendChild(refreshBtn);

    toast.appendChild(actions);
    document.body.appendChild(toast);

    setTimeout(function () {
      if (toast && toast.parentNode) toast.remove();
    }, 12000);
  }

  function renderList(items) {
    listEl.textContent = '';
    if (!items || !items.length) {
      var empty = document.createElement('div');
      empty.style.cssText = 'padding:20px;text-align:center;color:var(--ink3);font-size:13px;';
      empty.textContent = 'No notifications.';
      listEl.appendChild(empty);
      return;
    }
    items.forEach(function (n) {
      var a = document.createElement('a');
      a.href = n.link || fallbackUrl;
      a.style.cssText = 'display:block;padding:10px 14px;font-size:12.5px;border-bottom:1px solid var(--hair3);text-decoration:none;color:var(--ink);' + (n.read ? '' : 'font-weight:600;');

      var t = document.createElement('div');
      t.style.cssText = 'white-space:nowrap;overflow:hidden;text-overflow:ellipsis;';
      t.textContent = n.title || '';
      a.appendChild(t);

      if (n.body) {
        var b = document.createElement('div');
        b.style.cssText = 'color:var(--ink3);font-size:11.5px;margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;';
        b.textContent = n.body;
        a.appendChild(b);
      }

      var d = document.createElement('div');
      d.style.cssText = 'color:var(--ink4);font-size:11px;margin-top:2px;';
      d.textContent = n.date || '';
      a.appendChild(d);

      listEl.appendChild(a);
    });
  }

  function poll() {
    if (inFlight || document.visibilityState !== 'visible') return;
    inFlight = true;
    fetch('/notifications/poll', { credentials: 'same-origin', headers: { 'X-Requested-With': 'XMLHttpRequest' } })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data) return;
        if (dotEl) dotEl.style.display = data.unread > 0 ? '' : 'none';
        if (sidebarBadgeEl) {
          sidebarBadgeEl.textContent = data.unread > 0 ? String(data.unread) : '';
          sidebarBadgeEl.style.display = data.unread > 0 ? '' : 'none';
        }
        renderList(data.items || []);
        if (data.items && data.items.length) {
          var newest = data.items[0];
          if (newest.id > lastSeenId) {
            lastSeenId = newest.id;
            if (!newest.read) {
              if (typeof window.nseChime === 'function') window.nseChime();
              showToast(newest);
            }
          }
        }
      })
      .catch(function () {})
      .finally(function () { inFlight = false; });
  }

  setInterval(poll, 15000);
  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState === 'visible') poll();
  });
})();
