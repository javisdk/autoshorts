try {
  const t = localStorage.getItem("theme");
  if (t) document.documentElement.dataset.theme = JSON.parse(t);
} catch {}
