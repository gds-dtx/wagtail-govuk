// Sends a running admin job's steps one after another (govuk/admin_jobs.py).
// Without this script, "Run the next step" sends one step per click.
(() => {
  const box = document.querySelector("[data-admin-job]");
  if (!box) return;
  const form = box.querySelector("[data-admin-job-continue]");
  const status = box.querySelector("[data-admin-job-status]");
  const bar = box.querySelector("[data-admin-job-progress]");
  const token = form.querySelector("input[name=csrfmiddlewaretoken]").value;
  const MAX_ERRORS = 3;
  let running = false;

  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  const show = (job) => {
    const pages = job.pages === null ? "" : ` (${job.pages} pages fetched)`;
    status.textContent = job.total
      ? `${job.phase}: ${job.done} of ${job.total} ${job.units}${pages}.`
      : `${job.phase}${pages}…`;
    bar.max = Math.max(job.total, 1);
    bar.value = job.done;
  };

  const pause = (text) => {
    status.textContent = text;
    form.querySelector("button").textContent = "Continue";
    form.hidden = false;
    running = false;
  };

  async function run() {
    if (running) return;
    running = true;
    form.hidden = true;
    let errors = 0;
    for (;;) {
      let response = null;
      try {
        response = await fetch(form.action, {
          method: "POST",
          credentials: "same-origin",
          headers: { Accept: "application/json", "X-CSRFToken": token },
        });
      } catch {
        response = null;
      }
      if (response && response.status === 409) {
        // Another open page is sending this job's steps.
        await wait(5000);
        continue;
      }
      if (!response || !response.ok) {
        errors += 1;
        if (errors >= MAX_ERRORS) {
          pause("Paused: the site did not answer. Continue to try again.");
          return;
        }
        await wait(3000 * errors);
        continue;
      }
      errors = 0;
      const job = await response.json();
      if (job.state !== "running") {
        window.location.reload();
        return;
      }
      show(job);
    }
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    run();
  });
  if (box.hasAttribute("data-autostart")) run();
})();
