(function () {
  var requested = new URLSearchParams(window.location.search).get("origin");
  if (requested) return;
  // The server URL is the page's base (origin plus any path prefix, such as
  // https://host/wisdom), without the trailing slash.
  var origin = new URL(".", document.baseURI).href.replace(/\/$/, "");
  var link = document.getElementById("download");
  var label = document.getElementById("server-origin");
  var detail = document.getElementById("server-origin-detail");
  if (link) link.href = "extension/download?origin=" + encodeURIComponent(origin);
  if (label) label.textContent = origin;
  if (detail) detail.textContent = origin;
})();
