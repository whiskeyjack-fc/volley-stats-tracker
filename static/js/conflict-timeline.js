(function () {
  'use strict';

  /* ── Dark-theme colour palette ─────────────────────────────────────────── */
  var C = {
    setup:       'rgba(100,112,148,0.55)',  /* gray  — warm-up / hall setup  */
    reserve:     '#f5c842',                 /* yellow — reserve game         */
    game:        '#4f8ef7',                 /* blue  — main match            */
    travel:      'var(--travel-accent)',
    overlap:     'rgba(232,81,74,0.18)',    /* red fill for overlap region   */
    overlapEdge: 'rgba(232,81,74,0.75)',    /* red border of overlap         */
    text:        '#e4e7f0',
    textDark:    '#0f1117',
    muted:       '#8891b2',
    border:      '#2e3350',
    bg:          '#22263a',
    rowAlt:      'rgba(255,255,255,0.025)',
  };

  function minsOf(hhmm) {
    var p = (hhmm || '00:00').split(':');
    return parseInt(p[0], 10) * 60 + parseInt(p[1] || 0, 10);
  }
  function toHHMM(mins) {
    var day = Math.floor(mins / 1440);
    var time = ((mins % 1440) + 1440) % 1440;
    var h = Math.floor(time / 60), m = time % 60;
    return String(h).padStart(2, '0') + ':' + String(m).padStart(2, '0') +
      (day ? ' (' + (day > 0 ? '+' : '') + day + 'd)' : '');
  }
  function normTeam(name) {
    return String(name || '').replace(/\(\+\)/g, '').replace(/\s+/g, ' ').trim().toLowerCase();
  }
  function dateDay(value) {
    var p = (value || '').split('/');
    return p.length === 3 ? Date.UTC(Number(p[2]), Number(p[1]) - 1, Number(p[0])) / 86400000 : 0;
  }
  function dateTimeMins(value, anchorDay) {
    var parts = value.split(' ');
    return (dateDay(parts[0]) - anchorDay) * 1440 + minsOf(parts[1]);
  }
  function esc(s) {
    return String(s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  /* ── Build segment array for one match ─────────────────────────────────── */
  /*
   * Timing model (mirrors _parse_federation_xml in app.py):
   *
   * Promo (OHP / ODP / OBP) — senior reserve + main game:
   *   aanvang-150 → aanvang-90  : warm-up                    (60 min)
   *   aanvang-90  → aanvang-30  : reserve game, 3 sets        (60 min)
   *   aanvang-30  → aanvang     : pauze / court changeover    (30 min)
   *   aanvang     → aanvang+120 : main game, up to 5 sets    (120 min)
   *
   * Youth / other — warm-up + game:
   *   aanvang-60  → aanvang     : warm-up + court setup       (60 min)
   *   aanvang     → aanvang+120 : game, ≥4 sets (5th if 2-2)(120 min)
   */
  function buildRow(m, anchorDay) {
    var aanvang = minsOf(m.aanvangsuur) + (m.datum ? (dateDay(m.datum) - anchorDay) * 1440 : 0);
    var blockStart = m.start ? dateTimeMins(m.start, anchorDay) : null;
    var blockEnd = m.einde ? dateTimeMins(m.einde, anchorDay) : null;
    var isPromo = /^(OHP|ODP|OBP)/i.test(m.reeks || '') &&
      (blockStart === null || aanvang - blockStart >= 150);
    var segs = isPromo
      ? [
          { type: 'warmup',  start: aanvang - 150, end: aanvang - 90,  label: 'Warming-up (60 min)' },
          { type: 'reserve', start: aanvang - 90,  end: aanvang - 30,  label: 'Reserveploeg (60 min)' },
          { type: 'warmup',  start: aanvang - 30,  end: aanvang,       label: 'Warming-up hoofdploeg (30 min)' },
          { type: 'game',    start: aanvang,        end: aanvang + 120, label: 'Hoofdwedstrijd (~2u)' },
        ]
      : [
          { type: 'warmup',  start: aanvang - 60,  end: aanvang,       label: 'Warming-up (60 min)' },
          { type: 'game',    start: aanvang,        end: aanvang + 120, label: 'Wedstrijd (~2u, min. 4 sets)' },
        ];
    if (blockStart !== null) segs[0].start = blockStart;
    if (blockEnd !== null) segs[segs.length - 1].end = blockEnd;
    var travel = m.travel_minutes || 0;
    if (travel > 0) {
      var source = m.travel_status === 'estimated' ? '' : ' (standaard)';
      segs.unshift({ type: 'travel', start: segs[0].start - travel, end: segs[0].start,
                     label: 'Heenreis: ' + travel + ' min' + source });
      var lastEnd = segs[segs.length - 1].end;
      segs.push({ type: 'travel', start: lastEnd, end: lastEnd + travel,
                  label: 'Terugreis: ' + travel + ' min' + source });
    }
    var ploeg = (m.ploeg || m.thuisploeg || '');
    var rolSuffix = m.rol ? ' \u00b7 ' + m.rol : ''
    /* Opponent: the side that is not the Belvoc team (Belvoc-vs-Belvoc counts as home) */
    var isAway = !!m.bezoekersploeg && normTeam(ploeg) === normTeam(m.bezoekersploeg) &&
      normTeam(ploeg) !== normTeam(m.thuisploeg);
    var opponent = (isAway ? m.thuisploeg : m.bezoekersploeg) || '';
    segs.forEach(function (seg) {
      if (seg.type === 'game' && opponent) {
        seg.label += ' ' + (isAway ? '@ ' : 'vs ') + opponent;
      }
    });
    return {
      opponent:   opponent ? (isAway ? '@ ' : 'vs ') + opponent : '',
      segs:       segs,
      aanvang:    aanvang,
      isPromo:    isPromo,
      totalStart: segs[0].start,
      totalEnd:   segs[segs.length - 1].end,
      reeks:      m.reeks || '',
      ploeg:      ploeg + rolSuffix,
      highlight:  !!m.highlight,
      ghost:      !!m.ghost,
      reference:  !!m.reference,
    };
  }

  /* ── Sweep-line: bands where at least `minOverlap` rows are concurrently active ── */
  /* Reference rows (e.g. away matches) are drawn but do not count as hall occupancy. */
  function mergeOverlaps(rows, minOverlap) {
    minOverlap = minOverlap || 2;
    var delta = {};
    rows.forEach(function (r) {
      if (r.reference) return;
      delta[r.totalStart] = (delta[r.totalStart] || 0) + 1;
      delta[r.totalEnd]   = (delta[r.totalEnd]   || 0) - 1;
    });
    var times = Object.keys(delta).map(Number).sort(function (a, b) { return a - b; });
    var bands = [];
    var count = 0, bandStart = null;
    times.forEach(function (t) {
      count += delta[t];
      if (count >= minOverlap && bandStart === null) {
        bandStart = t;
      } else if (count < minOverlap && bandStart !== null) {
        bands.push({ start: bandStart, end: t });
        bandStart = null;
      }
    });
    return bands;
  }

  function segFill(type) {
    if (type === 'warmup') return C.setup;
    if (type === 'reserve') return C.reserve;
    if (type === 'travel') return C.travel;
    return C.game;
  }
  function segTextColor(type) { return type === 'reserve' || type === 'travel' ? C.textDark : C.text; }

  /* ── SVG renderer ─────────────────────────────────────────────────────── */
  function render(container, matches, minOverlap) {
    if (!matches.length) return;
    var anchorDay = matches[0].datum ? dateDay(matches[0].datum) : 0;
    var rows = matches.map(function (m) { return buildRow(m, anchorDay); });

    /* Time-axis range */
    var allMins = rows.reduce(function (a, r) { return a.concat([r.totalStart, r.totalEnd]); }, []);
    var tMin = Math.floor((Math.min.apply(null, allMins) - 10) / 30) * 30;
    var tMax = Math.ceil( (Math.max.apply(null, allMins) + 10) / 30) * 30;
    var range = tMax - tMin;

    /* Layout */
    var labelW = 172, padR = 16, rowH = 42, barH = 26, barY = (rowH - barH) / 2;
    var axisH = 28, legendH = 52;
    var svgW   = Math.max(container.offsetWidth || 680, 480);
    var chartW = svgW - labelW - padR;
    var nRows  = rows.length;
    var totalH = nRows * rowH + axisH + legendH + 8;

    function xOf(m)   { return labelW + (m - tMin) / range * chartW; }
    function wOf(s,e) { return (e - s) / range * chartW; }

    var bands = mergeOverlaps(rows, minOverlap);
    var els = [];

    /* Chart background */
    els.push('<rect x="' + labelW + '" y="0" width="' + chartW + '" height="' + (nRows * rowH) + '" fill="' + C.bg + '" rx="4"/>');

    /* Overlap bands (drawn first, behind bars) */
    bands.forEach(function (b) {
      var bx = xOf(b.start), bw = wOf(b.start, b.end);
      els.push('<rect x="' + bx + '" y="0" width="' + bw + '" height="' + (nRows * rowH) + '" fill="' + C.overlap + '"/>');
      els.push('<line x1="' + bx + '" y1="0" x2="' + bx + '" y2="' + (nRows * rowH) + '" stroke="' + C.overlapEdge + '" stroke-width="1.5"/>');
      els.push('<line x1="' + (bx + bw) + '" y1="0" x2="' + (bx + bw) + '" y2="' + (nRows * rowH) + '" stroke="' + C.overlapEdge + '" stroke-width="1.5"/>');
      /* Duration label at top of band */
      if (bw > 30) {
        var durMins = b.end - b.start;
        els.push('<text x="' + (bx + bw / 2) + '" y="11" text-anchor="middle" fill="' + C.overlapEdge + '" font-size="9" font-weight="700">' + durMins + '\u00a0min</text>');
      }
    });

    /* Grid lines + axis labels */
    for (var t = tMin; t <= tMax; t += 30) {
      var gx = xOf(t), isMajor = t % 60 === 0;
      els.push('<line x1="' + gx + '" y1="0" x2="' + gx + '" y2="' + (nRows * rowH) + '" stroke="' + C.border + '" stroke-width="' + (isMajor ? '1' : '0.5') + '"/>');
      els.push('<text x="' + gx + '" y="' + (nRows * rowH + axisH - 8) + '" fill="' + (isMajor ? C.muted : 'rgba(136,145,178,0.45)') + '" text-anchor="middle" font-size="10">' + toHHMM(t) + '</text>');
    }

    /* Axis baseline */
    els.push('<line x1="' + labelW + '" y1="' + (nRows * rowH) + '" x2="' + (labelW + chartW) + '" y2="' + (nRows * rowH) + '" stroke="' + C.border + '"/>');

    /* Rows */
    rows.forEach(function (row, ri) {
      var ry = ri * rowH;
      if (ri % 2 === 1) {
        els.push('<rect x="' + labelW + '" y="' + ry + '" width="' + chartW + '" height="' + rowH + '" fill="' + C.rowAlt + '"/>');
      }

      row.segs.forEach(function (seg) {
        var sx = xOf(seg.start), sw = wOf(seg.start, seg.end);
        var fill = segFill(seg.type), tc = segTextColor(seg.type);
        var ghostAttr = row.ghost ? ' fill-opacity="0.55" stroke="var(--accent)" stroke-width="1.5" stroke-dasharray="4,3"' : '';
        els.push('<rect x="' + sx + '" y="' + (ry + barY) + '" width="' + sw + '" height="' + barH + '" fill="' + fill + '"' + ghostAttr + ' rx="3"><title>' + esc(seg.label) + '</title></rect>');

        /* Dashed kickoff line at the start of the main game */
        if (seg.type === 'game') {
          var ax = xOf(row.aanvang);
          els.push('<line x1="' + ax + '" y1="' + (ry + barY) + '" x2="' + ax + '" y2="' + (ry + barY + barH) + '" stroke="rgba(255,255,255,0.4)" stroke-width="1.5" stroke-dasharray="3,2"/>');
        }

        /* Label inside segment */
        if (sw > 46) {
          var shortName = { setup: 'Setup', warmup: 'Warm-up', reserve: 'Reserve', game: 'Wedstrijd', travel: 'Reistijd' }[seg.type] || seg.type;
          if (seg.type === 'game' && row.opponent && sw > 70) {
            /* ~5.8px per character at 10px bold; keep a small margin on each side */
            var maxChars = Math.max(4, Math.floor((sw - 8) / 5.8));
            shortName = row.opponent.length > maxChars ? row.opponent.slice(0, maxChars - 1) + '\u2026' : row.opponent;
          }
          var timeRange = toHHMM(seg.start) + '\u2013' + toHHMM(seg.end);
          els.push('<text x="' + (sx + sw / 2) + '" y="' + (ry + barY + barH / 2 - 3) + '" text-anchor="middle" fill="' + tc + '" font-size="10" font-weight="600" pointer-events="none">' + esc(shortName) + '</text>');
          if (sw > 72) {
            els.push('<text x="' + (sx + sw / 2) + '" y="' + (ry + barY + barH / 2 + 9) + '" text-anchor="middle" fill="' + tc + '" font-size="9" opacity=".8" pointer-events="none">' + timeRange + '</text>');
          }
        }
      });

      /* Left label — reeks (small, muted) above team name */
      var lx = labelW - 8;
      var reeksLbl = row.reeks.length > 20 ? row.reeks.slice(0, 19) + '\u2026' : row.reeks;
      var ploegLbl = row.ploeg.length  > 24 ? row.ploeg.slice(0, 23)  + '\u2026' : row.ploeg;
      var labelFill = row.highlight || row.ghost ? 'var(--accent)' : C.text;
      var labelWeight = row.highlight || row.ghost ? '700' : '500';
      els.push('<text x="' + lx + '" y="' + (ry + rowH / 2 - 4) + '" text-anchor="end" fill="' + C.muted + '" font-size="9.5">' + esc(reeksLbl) + '</text>');
      els.push('<text x="' + lx + '" y="' + (ry + rowH / 2 + 9) + '" text-anchor="end" fill="' + labelFill + '" font-size="11" font-weight="' + labelWeight + '">' + esc(ploegLbl) + '</text>');
    });

    /* Legend */
    var legendY = nRows * rowH + axisH + 6;
    var legendItems = [
      { fill: C.setup,   stroke: null,          text: 'Warm-up' },
      { fill: C.reserve, stroke: null,          text: 'Reserveploeg' },
      { fill: C.game,    stroke: null,          text: 'Hoofdwedstrijd' },
      { fill: C.overlap, stroke: C.overlapEdge, text: 'Overlaptijd' },
    ];
    if (rows.some(function (row) { return row.segs.some(function (seg) { return seg.type === 'travel'; }); })) {
      legendItems.push({ fill: C.travel, stroke: null, text: 'Reistijd' });
    }
    if (rows.some(function (row) { return row.ghost; })) {
      legendItems.push({ fill: C.game, stroke: 'var(--accent)', text: 'Voorgesteld tijdstip' });
    }
    if (rows.some(function (row) { return row.highlight; })) {
      legendItems.push({ fill: 'var(--accent)', stroke: null, text: 'Wedstrijd in conflict' });
    }
    var lxLegend = 0;
    legendItems.forEach(function (item) {
      var itemWidth = item.text.length * 6.5 + 28;
      if (lxLegend && lxLegend + itemWidth > svgW) {
        lxLegend = 0;
        legendY += 18;
      }
      var strokeAttr = item.stroke ? ' stroke="' + item.stroke + '" stroke-width="1"' : '';
      els.push('<rect x="' + lxLegend + '" y="' + legendY + '" width="13" height="13" fill="' + item.fill + '"' + strokeAttr + ' rx="2"/>');
      els.push('<text x="' + (lxLegend + 17) + '" y="' + (legendY + 10) + '" fill="' + C.muted + '" font-size="10">' + esc(item.text) + '</text>');
      lxLegend += itemWidth;
    });

    container.innerHTML =
      '<svg xmlns="http://www.w3.org/2000/svg" width="' + svgW + '" height="' + totalH + '"' +
      ' viewBox="0 0 ' + svgW + ' ' + totalH + '"' +
      ' style="display:block;font-family:\'Segoe UI\',system-ui,sans-serif;overflow:visible">' +
      els.join('') + '</svg>';
  }

  /* ── Bootstrap ────────────────────────────────────────────────────────── */
  /* Timelines inside a closed <details> are rendered when it is opened (they have no width before). */
  function initAll(root) {
    (root && root.querySelectorAll ? root : document).querySelectorAll('.conflict-timeline[data-matches]').forEach(function (el) {
      if (el.closest('details:not([open])')) return;
      var minOverlap = parseInt(el.dataset.minOverlap, 10) || 2;
      try { render(el, JSON.parse(el.dataset.matches), minOverlap); }
      catch (e) { console.error('Timeline render error:', e); }
    });
  }

  document.addEventListener('toggle', function (e) {
    if (e.target.tagName === 'DETAILS' && e.target.open) initAll(e.target);
  }, true);

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () { initAll(); });
  } else {
    initAll();
  }

  var _rt;
  window.addEventListener('resize', function () { clearTimeout(_rt); _rt = setTimeout(function () { initAll(); }, 150); });
}());
