/* Leaflet + OpenStreetMap tiles. Leaflet itself is vendored (static/vendor/leaflet); only tiles need the internet.
   If tiles can't load (offline) the markers/route still draw and a notice is shown. */
(function () {
  var COLORS = {origin: '#1b8a4b', dest: '#c0392b', truck: '#2457c5'};
  window.EagleMap = {
    init: function (id, data) {
      var el = document.getElementById(id);
      if (!el || !window.L || !data) return;
      var map = L.map(el, {scrollWheelZoom: false, attributionControl: true});
      var tiles = L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',
        {maxZoom: 18, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'}).addTo(map);
      var note = document.createElement('div');
      note.className = 'map-note'; note.style.display = 'none';
      note.textContent = 'Map tiles unavailable (offline?) - showing points and route only.';
      el.parentNode.insertBefore(note, el.nextSibling);
      var errs = 0;
      tiles.on('tileerror', function () { if (++errs >= 3) note.style.display = 'block'; });
      tiles.on('load', function () { if (errs < 3) el.setAttribute('data-tiles', 'loaded'); });
      var bounds = [];
      (data.lines || []).forEach(function (l) {
        L.polyline([l.a, l.b], {color: '#14213d', weight: 3, opacity: 0.7, dashArray: '6 8'}).addTo(map).bindTooltip(l.label + ' (straight line)');
        bounds.push(l.a, l.b);
      });
      (data.points || []).forEach(function (p) {
        var icon = L.divIcon({className: 'eg-pin', html: '<span style="background:' + (COLORS[p.kind] || '#555') + '"></span>', iconSize: [18, 18], iconAnchor: [9, 9]});
        L.marker([p.lat, p.lng], {icon: icon}).addTo(map).bindTooltip(p.label);
        bounds.push([p.lat, p.lng]);
      });
      if (bounds.length) map.fitBounds(bounds, {padding: [30, 30], maxZoom: 11}); else map.setView([39.0, -104.8], 6);
      el.setAttribute('data-ready', '1');
      setTimeout(function () { map.invalidateSize(); }, 200);
    }
  };
})();
