/* global __webpack_hash__ */

const hot = import.meta.webpackHot;
const events = new EventSource("/__hmr");
let pending = Promise.resolve();

function showCompileError() {
  if (document.querySelector("[data-asf-dev-error]")) return;
  const alert = document.createElement("aside");
  alert.setAttribute("role", "alert");
  alert.dataset.asfDevError = "";
  alert.textContent = "Frontend compilation failed. Waiting for changes.";
  document.body.prepend(alert);
}

events.addEventListener("message", ({ data }) => {
  const { status, hash } = JSON.parse(data);
  pending = pending
    .then(async () => {
      if (status === "failed") {
        showCompileError();
        return;
      }
      if (hash !== __webpack_hash__ && (!hot || !(await hot.check(true)))) {
        location.reload();
        return;
      }
      document.querySelector("[data-asf-dev-error]")?.remove();
    })
    .catch(() => location.reload());
});
