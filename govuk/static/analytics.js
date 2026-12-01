// Google Analytics 4, loaded only once the reader has accepted analytics cookies.
// The server says whether they have (data-consent); the banner says so later
// with "app:cookie-consent". Not a module, so document.currentScript is set.
(function () {
  const tag = document.currentScript;
  const id = tag.dataset.gaId;
  const removed = ["cookie_consent", "page_feedback"];
  if (tag.dataset.removeSearchText === "true") {
    removed.push("q", "question");
  }
  let started = false;

  function cleaned(address) {
    const url = new URL(address);
    removed.forEach((name) => url.searchParams.delete(name));
    return url.toString();
  }

  function start() {
    window[`ga-disable-${id}`] = false;
    if (started) {
      return;
    }
    started = true;
    window.dataLayer = window.dataLayer || [];
    // gtag.js reads the arguments object itself, so not an arrow function.
    window.gtag = function () {
      window.dataLayer.push(arguments);
    };
    window.gtag("consent", "default", {
      ad_storage: "denied",
      ad_user_data: "denied",
      ad_personalization: "denied",
      analytics_storage: "granted",
    });
    window.gtag("js", new Date());
    const config = {
      allow_google_signals: false,
      allow_ad_personalization_signals: false,
      page_location: cleaned(window.location.href),
    };
    // The previous page on this site can carry the same parameters.
    if (document.referrer && new URL(document.referrer).origin === window.location.origin) {
      config.page_referrer = cleaned(document.referrer);
    }
    window.gtag("config", id, config);

    const loader = document.createElement("script");
    loader.async = true;
    loader.src = `https://www.googletagmanager.com/gtag/js?id=${encodeURIComponent(id)}`;
    document.head.appendChild(loader);
  }

  // GA sets its cookies on the widest domain it can, so try each one.
  function stop() {
    window[`ga-disable-${id}`] = true;
    const names = document.cookie
      .split(";")
      .map((cookie) => cookie.split("=")[0].trim())
      .filter((name) => name === "_ga" || name.startsWith("_ga_"));
    const labels = window.location.hostname.split(".");
    names.forEach((name) => {
      document.cookie = `${name}=; Max-Age=0; Path=/`;
      for (let i = 0; i < labels.length - 1; i += 1) {
        document.cookie = `${name}=; Max-Age=0; Path=/; Domain=${labels.slice(i).join(".")}`;
      }
    });
  }

  if (tag.dataset.consent === "yes") {
    start();
  } else {
    stop();
  }
  document.addEventListener("app:cookie-consent", (event) => {
    if (event.detail.accepted) {
      start();
    } else {
      stop();
    }
  });
})();
