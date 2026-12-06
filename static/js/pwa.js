(function () {
  window.__deferredInstallPrompt = null;

  if ('serviceWorker' in navigator) {
    window.addEventListener('load', () => {
      navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch((err) => {
        console.warn('ServiceWorker registration failed:', err);
      });
    });
  }

  window.addEventListener('beforeinstallprompt', (e) => {
    e.preventDefault();
    window.__deferredInstallPrompt = e;
    window.dispatchEvent(new Event('yamcha:install-available'));
  });

  window.addEventListener('appinstalled', () => {
    window.__deferredInstallPrompt = null;
    window.dispatchEvent(new Event('yamcha:app-installed'));
  });

  window.triggerYamchaPwaInstall = async function () {
    if (!window.__deferredInstallPrompt) {
      await new Promise((resolve) => {
        const timer = setTimeout(resolve, 2500);
        window.addEventListener(
          'yamcha:install-available',
          () => {
            clearTimeout(timer);
            resolve();
          },
          { once: true }
        );
      });
    }

    if (window.__deferredInstallPrompt) {
      window.__deferredInstallPrompt.prompt();
      const choice = await window.__deferredInstallPrompt.userChoice;
      window.__deferredInstallPrompt = null;
      return choice && choice.outcome === 'accepted' ? 'accepted' : 'dismissed';
    }
    return 'unavailable';
  };
})();