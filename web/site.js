'use strict';

(() => {
  const header = document.querySelector('.header-inner, .topbar');
  if (!header) return;
  const unified = header.classList.contains('header-inner');
  const status = document.createElement(unified ? 'details' : 'a');
  status.className = unified ? 'site-health' : 'pill';
  let headline = status;
  let messages;
  if (unified) {
    headline = document.createElement('summary');
    messages = document.createElement('ul');
    const operations = document.createElement('a');
    operations.href = '/operations/#notifications';
    operations.textContent = 'Open Operations';
    status.append(headline, messages, operations);
  } else {
    status.href = '/operations/#notifications';
  }
  header.append(status);
  headline.textContent = 'Health · Checking';

  async function update() {
    try {
      const response = await fetch('/api/lab/summary', { cache: 'no-store', signal: AbortSignal.timeout(5000) });
      if (!response.ok) throw Error('Health unavailable');
      const data = await response.json();
      const fresh = data.sampled && Date.now() / 1000 - data.sampled < 180;
      headline.textContent = !fresh ? 'Health · Waiting' : data.count ? `${data.count} active alert${data.count === 1 ? '' : 's'}` : 'Health · OK';
      status.dataset.state = !fresh ? 'waiting' : data.severity || 'ok';
      if (messages) {
        messages.replaceChildren(...data.alerts.map(alert => {
          const item = document.createElement('li');
          item.textContent = alert.message;
          return item;
        }));
      }
    } catch {
      headline.textContent = 'Health · Unavailable';
      status.dataset.state = 'waiting';
      messages?.replaceChildren();
    }
  }
  update();
  setInterval(() => { if (!document.hidden) update(); }, 60000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) update(); });

  if ('serviceWorker' in navigator && window.isSecureContext) {
    navigator.serviceWorker.register('/sw.js').catch(() => {});
  }
})();
