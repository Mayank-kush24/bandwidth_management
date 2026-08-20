(function () {
  const COLORS = {
    green: "#0f8a4d",
    amber: "#b3730a",
    red: "#c8102e",
  };

  function drawSparks() {
    if (typeof Chart === "undefined") return;
    document.querySelectorAll("canvas.spark").forEach((el) => {
      if (el.dataset.charted) return;
      let points = [];
      try {
        points = JSON.parse(el.getAttribute("data-points") || "[]");
      } catch (_) {
        return;
      }
      if (!points.length) return;
      el.dataset.charted = "1";
      const color = COLORS[el.dataset.band] || "#0e1116";
      // Lock canvas pixel size so Chart.js cannot inflate the row.
      el.style.width = "118px";
      el.style.height = "30px";
      new Chart(el, {
        type: "line",
        data: {
          labels: points.map((_, i) => i + 1),
          datasets: [
            {
              data: points,
              borderColor: color,
              backgroundColor: color + "22",
              borderWidth: 2,
              pointRadius: 0,
              tension: 0.35,
              fill: true,
            },
          ],
        },
        options: {
          responsive: false,
          animation: false,
          plugins: { legend: { display: false }, tooltip: { enabled: false } },
          scales: {
            x: { display: false },
            y: { display: false, beginAtZero: true },
          },
        },
      });
    });
  }

  drawSparks();
  document.body.addEventListener("htmx:afterSwap", drawSparks);
})();
