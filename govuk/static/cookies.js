// The cookie banner works as a form on its own (see includes/cookie_banner.html).
// With JavaScript the choice is posted in the background and the confirmation
// replaces the question in place; analytics.js hears "app:cookie-consent".

function setCookieBanner() {
  const banner = document.getElementById("cookie-banner");
  if (!banner) {
    return;
  }
  const form = banner.querySelector(".js-cookie-banner-question");

  // After a post without JavaScript the address carries ?cookie_consent=; a
  // reload or a copied link should not show the confirmation again.
  const url = new URL(window.location.href);
  if (url.searchParams.has("cookie_consent")) {
    url.searchParams.delete("cookie_consent");
    window.history.replaceState(window.history.state, "", url);
  }

  banner.querySelectorAll(".js-cookie-banner-hide").forEach((link) => {
    link.addEventListener("click", (event) => {
      event.preventDefault();
      banner.hidden = true;
    });
  });

  if (!form) {
    return;
  }
  // event.submitter tells Accept from Reject; older browsers do not set it.
  let pressed = null;
  form.querySelectorAll("button[name='cookies']").forEach((button) => {
    button.addEventListener("click", () => {
      pressed = button;
    });
  });

  form.addEventListener("submit", (event) => {
    const button = event.submitter || pressed;
    if (!button || !button.value) {
      return;
    }
    event.preventDefault();

    const data = new FormData(form);
    data.set("cookies", button.value);
    fetch(form.action, {
      method: "POST",
      body: data,
      credentials: "same-origin",
      headers: { "X-Requested-With": "fetch" },
    })
      .then((response) => {
        if (!response.ok) {
          throw new Error(`Cookie settings not saved: ${response.status}`);
        }
        const accepted = button.value === "accept";
        const message = banner.querySelector(
          accepted ? ".js-cookie-banner-accepted" : ".js-cookie-banner-rejected",
        );
        form.hidden = true;
        message.hidden = false;
        message.focus();
        document.dispatchEvent(
          new CustomEvent("app:cookie-consent", { detail: { accepted } }),
        );
      })
      .catch((error) => {
        console.error(error);
      });
  });
}

setCookieBanner();
