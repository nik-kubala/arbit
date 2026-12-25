(() => {
  const h = location.hash || "";
  if (/^#\/(?:arb|analytics|bandwidth|books|b|odds|quality|servers|ops|proxy|review|bettracker)(?:\/|$)/.test(h)) {
    location.replace("/classic" + h);
  }
})();
