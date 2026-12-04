// import global styles and bootstrap javascript
import "@/scss/styles.scss";
import "bootstrap";

// fill in the review badges on load, after review work, and when returning to a cached page
let countsRequest = 0;
async function refreshReviewCounts() {
  const link = document.querySelector<HTMLAnchorElement>("#reviews-header-link");
  if (!link) return;
  const request = ++countsRequest;
  try {
    const response = await fetch("/reviews/counts/", { headers: { Accept: "application/json" } });
    if (!response.ok || request !== countsRequest) return;
    const counts: Record<string, number> = await response.json();
    document.querySelectorAll<HTMLElement>("[data-review-count]").forEach(badge => {
      const count = counts[badge.dataset.reviewCount!];
      if (typeof count !== "number") return;
      badge.textContent = String(count);
      badge.hidden = count === 0;
    });
    link.setAttribute(
      "aria-label",
      counts.total ? `Reviews, ${counts.total} needing your action` : "Reviews"
    );
  } catch {
    // leave the badges as they are
  }
}
refreshReviewCounts();
window.addEventListener("reviews-changed", refreshReviewCounts);
window.addEventListener("pageshow", event => {
  if (event.persisted) refreshReviewCounts();
});
