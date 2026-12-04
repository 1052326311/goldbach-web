function initSponsorMarquee(grid) {
  if (!grid) return;
  const originals = Array.from(grid.children).filter(node => node.tagName === 'FIGURE');
  if (originals.length < 4) return;

  const prepCard = card => {
    for (const el of card.querySelectorAll('a, img')) {
      el.draggable = false;
      if (el.tagName === 'IMG') el.loading = 'eager';
    }
    return card;
  };
  originals.forEach(prepCard);

  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
  const BASE_SPEED = 200; // px/s drift
  let rafId = 0;
  let lastFrame = 0;
  let lastWidth = 0;
  let isMarquee = false;
  let stage = null;
  let tracks = [];
  let cycles = [0, 0];
  let offsets = [0, 0];
  let staggered = false;
  let velocity = 0;
  let resumeAt = 0;
  let dragging = false;
  let inViewport = true;
  let activePointer = null;
  let startX = 0;
  let lastX = 0;
  let lastMoveTime = 0;
  let dragMoved = false;
  let suppressClickUntil = 0;

  const wrap = (value, cycle) => (cycle > 0 ? ((value % cycle) + cycle) % cycle : 0);

  function renderTracks() {
    for (let i = 0; i < tracks.length; i++) {
      const pos = wrap(offsets[i], cycles[i]);
      tracks[i].style.transform = 'translate3d(' + (-pos).toFixed(2) + 'px, 0, 0)';
    }
  }

  function step(now) {
    rafId = 0;
    if (!isMarquee) return;
    const dt = lastFrame ? Math.min(0.05, Math.max(0, (now - lastFrame) / 1000)) : 0;
    lastFrame = now;
    if (dt > 0 && !dragging && inViewport && !document.hidden) {
      if (Math.abs(velocity) > 2) {
        const delta = velocity * dt;
        offsets[0] += delta;
        offsets[1] += delta;
        velocity *= Math.exp(-dt * 5.5);
      } else {
        velocity = 0;
        if (!reducedMotion.matches && now >= resumeAt) {
          const delta = BASE_SPEED * dt;
          offsets[0] += delta;
          offsets[1] += delta;
        }
      }
      renderTracks();
    }
    rafId = window.requestAnimationFrame(step);
  }

  function startLoop() {
    if (!rafId && isMarquee) {
      lastFrame = 0;
      rafId = window.requestAnimationFrame(step);
    }
  }

  function stopLoop() {
    if (rafId) {
      window.cancelAnimationFrame(rafId);
      rafId = 0;
    }
  }

  function measureSingleRowWidth() {
    const probe = document.createElement('div');
    probe.style.cssText = 'position:absolute;left:-99999px;top:0;visibility:hidden;display:flex;flex-wrap:nowrap;gap:.5rem;pointer-events:none;width:max-content;';
    for (const card of originals) probe.append(card.cloneNode(true));
    grid.append(probe);
    const width = probe.scrollWidth;
    probe.remove();
    return width;
  }

  function populateTrack(track, items, viewportWidth) {
    track.replaceChildren();
    for (const item of items) track.append(item);
    // Append one clone set first so we can measure exact cycle distance including CSS gap.
    const firstClones = items.map(item => {
      const clone = prepCard(item.cloneNode(true));
      clone.setAttribute('aria-hidden', 'true');
      for (const link of clone.querySelectorAll('a')) link.tabIndex = -1;
      return clone;
    });
    for (const clone of firstClones) track.append(clone);
    const cycleWidth = firstClones[0].offsetLeft - items[0].offsetLeft;
    if (cycleWidth <= 0) return 0;
    const totalCopies = Math.min(12, Math.max(3, Math.ceil((viewportWidth + cycleWidth * 2) / cycleWidth)));
    for (let c = 2; c < totalCopies; c++) {
      for (const item of items) {
        const clone = prepCard(item.cloneNode(true));
        clone.setAttribute('aria-hidden', 'true');
        for (const link of clone.querySelectorAll('a')) link.tabIndex = -1;
        track.append(clone);
      }
    }
    return cycleWidth;
  }

  function mountStatic() {
    stopLoop();
    isMarquee = false;
    stage = null;
    tracks = [];
    cycles = [0, 0];
    grid.classList.remove('is-marquee');
    grid.replaceChildren(...originals);
  }

  function mountMarquee(viewportWidth) {
    const prevRatios = [
      cycles[0] > 0 ? wrap(offsets[0], cycles[0]) / cycles[0] : 0,
      cycles[1] > 0 ? wrap(offsets[1], cycles[1]) / cycles[1] : 0,
    ];
    const rowItems = [[], []];
    originals.forEach((card, index) => rowItems[index % 2].push(card));

    const nextStage = document.createElement('div');
    nextStage.className = 'sponsor-marquee-stage';
    nextStage.tabIndex = 0;
    const heading = grid.closest('.sponsor-wall')?.querySelector('h2')?.textContent || '';
    nextStage.setAttribute('aria-label', lang === 'zh'
      ? heading + '双行循环展示，支持拖动或横向滚轮控制'
      : (heading ? heading + ': ' : '') + 'logos in two looping rows; drag or scroll horizontally to browse');

    const nextTracks = [0, 1].map(() => {
      const row = document.createElement('div');
      row.className = 'sponsor-marquee-row';
      const track = document.createElement('div');
      track.className = 'sponsor-marquee-track';
      row.append(track);
      nextStage.append(row);
      return track;
    });

    grid.classList.add('is-marquee');
    grid.replaceChildren(nextStage);

    const nextCycles = [
      populateTrack(nextTracks[0], rowItems[0], viewportWidth),
      populateTrack(nextTracks[1], rowItems[1], viewportWidth),
    ];
    if (nextCycles[0] <= 0 || nextCycles[1] <= 0) {
      mountStatic();
      return;
    }

    stage = nextStage;
    tracks = nextTracks;
    cycles = nextCycles;
    if (!staggered) {
      const avgCard = cycles[1] / Math.max(1, rowItems[1].length);
      offsets = [0, Math.round(avgCard * 0.55)];
      staggered = true;
    } else {
      offsets = [prevRatios[0] * cycles[0], prevRatios[1] * cycles[1]];
    }

    stage.addEventListener('pointerdown', e => {
      if (e.pointerType === 'mouse' && e.button !== 0) return;
      dragging = true;
      activePointer = e.pointerId;
      startX = lastX = e.clientX;
      lastMoveTime = performance.now();
      dragMoved = false;
      velocity = 0;
      stage.classList.add('is-dragging');
    });

    stage.addEventListener('pointermove', e => {
      if (!dragging || e.pointerId !== activePointer) return;
      const now = performance.now();
      const dx = e.clientX - lastX;
      if (!dragMoved && Math.abs(e.clientX - startX) >= 5) {
        dragMoved = true;
        try { stage.setPointerCapture(e.pointerId); } catch {}
      }
      if (dragMoved) {
        offsets[0] -= dx;
        offsets[1] -= dx;
        const dt = Math.max(4, now - lastMoveTime) / 1000;
        const instant = -dx / dt;
        velocity = velocity * 0.65 + instant * 0.35;
        renderTracks();
      }
      lastX = e.clientX;
      lastMoveTime = now;
    });

    const endDrag = e => {
      if (!dragging || e.pointerId !== activePointer) return;
      dragging = false;
      activePointer = null;
      stage.classList.remove('is-dragging');
      try { if (stage.hasPointerCapture(e.pointerId)) stage.releasePointerCapture(e.pointerId); } catch {}
      if (dragMoved) {
        suppressClickUntil = performance.now() + 260;
        resumeAt = performance.now() + 900;
        velocity = Math.max(-1400, Math.min(1400, velocity));
      } else {
        velocity = 0;
        // A click is the only thing that stops the drift; it holds the list still briefly.
        resumeAt = performance.now() + 5000;
      }
    };
    stage.addEventListener('pointerup', endDrag);
    stage.addEventListener('pointercancel', endDrag);

    stage.addEventListener('click', e => {
      if (performance.now() < suppressClickUntil) {
        e.preventDefault();
        e.stopPropagation();
      }
    }, true);
    stage.addEventListener('click', () => {
      if (performance.now() >= suppressClickUntil) resumeAt = performance.now() + 5000;
    });

    stage.addEventListener('wheel', e => {
      const horizontal = Math.abs(e.deltaX) > 0 && Math.abs(e.deltaX) >= Math.abs(e.deltaY) * 0.5;
      const shiftWheel = e.shiftKey && e.deltaY !== 0;
      if (!horizontal && !shiftWheel) return;
      e.preventDefault();
      const scale = e.deltaMode === 1 ? 24 : 1;
      const stepDelta = (horizontal ? e.deltaX : e.deltaY) * scale;
      offsets[0] += stepDelta;
      offsets[1] += stepDelta;
      velocity = 0;
      resumeAt = performance.now() + 1200;
      renderTracks();
    }, {passive: false});

    stage.addEventListener('keydown', e => {
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
      e.preventDefault();
      const delta = e.key === 'ArrowRight' ? 180 : -180;
      offsets[0] += delta;
      offsets[1] += delta;
      velocity = 0;
      resumeAt = performance.now() + 1400;
      renderTracks();
    });

    isMarquee = true;
    renderTracks();
    startLoop();
  }

  function updateLayout(force = false) {
    const viewportWidth = grid.clientWidth;
    if (!viewportWidth) return;
    if (!force && Math.abs(viewportWidth - lastWidth) < 2) return;
    lastWidth = viewportWidth;
    const singleRowWidth = measureSingleRowWidth();
    if (singleRowWidth <= viewportWidth) {
      if (isMarquee) mountStatic();
    } else {
      mountMarquee(viewportWidth);
    }
  }

  new IntersectionObserver(([entry]) => {
    inViewport = entry.isIntersecting;
  }, {threshold: 0.01}).observe(grid);

  if (typeof ResizeObserver === 'function') {
    let timer = 0;
    new ResizeObserver(() => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => updateLayout(false), 80);
    }).observe(grid.parentElement || grid);
  }

  updateLayout(true);
  if (document.fonts && document.fonts.ready) {
    document.fonts.ready.then(() => updateLayout(true));
  }
}

function scheduleSponsorMarquee() {
  const walls = [...document.querySelectorAll('.sponsor-wall')];
  if (!walls.length) return;
  const start = wall => initSponsorMarquee(wall.querySelector('.sponsor-grid'));
  if (typeof IntersectionObserver !== 'function') {
    walls.forEach(start);
    return;
  }
  const observer = new IntersectionObserver(entries => {
    if (entries.some(entry => entry.isIntersecting)) {
      observer.disconnect();
      walls.forEach(start);
    }
  }, {rootMargin: '350px 0px'});
  walls.forEach(wall => observer.observe(wall));
}

for (const img of document.querySelectorAll('.author-avatar img')) {
  img.addEventListener('error', () => img.remove());
}
scheduleSponsorMarquee();
loadStatus();
window.setInterval(loadStatus, 120000);
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && Date.now() - lastOverviewAt >= OVERVIEW_MIN_INTERVAL) {
    loadStatus();
  }
});

// Orientation and hand feel: sticky masthead state, section spy, back-to-top, segment pills, dialogs, keys.
(() => {
  const masthead = document.querySelector('.masthead');
  const rootStyle = document.documentElement.style;
  if (masthead) {
    const syncHeight = () => rootStyle.setProperty('--masthead-h', masthead.offsetHeight + 'px');
    syncHeight();
    if (typeof ResizeObserver === 'function') new ResizeObserver(syncHeight).observe(masthead);
  }
  const groups = () => document.querySelectorAll('.rankings-modes, .research-map-v4 .rm-segments');
  const placeAll = () => groups().forEach(placePill);
  document.addEventListener('click', event => {
    const group = event.target.closest?.('.rankings-modes, .rm-segments');
    if (group) requestAnimationFrame(() => placePill(group));
  });
  let resizeTimer = 0;
  window.addEventListener('resize', () => {
    window.clearTimeout(resizeTimer);
    resizeTimer = window.setTimeout(placeAll, 120);
  });
  placeAll();
  document.fonts?.ready.then(placeAll);

  for (const dialog of document.querySelectorAll('dialog')) {
    dialog.addEventListener('click', event => {
      if (event.target !== dialog || !event.detail) return;
      const box = dialog.getBoundingClientRect();
      if (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom) dialog.close();
    });
  }

  document.addEventListener('keydown', event => {
    if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
    const typing = event.target.closest?.('input, textarea, select, [contenteditable]');
    if (event.key === '/' && !typing) {
      const search = document.getElementById('rm-search');
      if (!search || !search.offsetParent) return;
      event.preventDefault();
      search.focus({preventScroll: true});
      search.scrollIntoView({block: 'center', behavior: motionOK() ? 'smooth' : 'auto'});
    } else if (event.key === 'Escape') {
      if (navigation.classList.contains('expanded')) {
        navigation.classList.remove('expanded');
        menu.setAttribute('aria-expanded', 'false');
        menu.focus();
      } else if (!typing && !document.querySelector('dialog[open]')) {
        researchMap.clearFocus();
      }
    }
  });

  if (typeof IntersectionObserver !== 'function') return;
  const marker = height => {
    const node = document.createElement('div');
    node.setAttribute('aria-hidden', 'true');
    node.style.cssText = 'position:absolute;top:0;left:0;width:1px;pointer-events:none;height:' + height;
    document.body.append(node);
    return node;
  };
  if (masthead) {
    new IntersectionObserver(([entry]) => masthead.classList.toggle('is-scrolled', !entry.isIntersecting)).observe(marker('8px'));
  }
  const toTop = document.querySelector('.to-top');
  if (toTop) {
    let farDown = false;
    let nearEnd = false;
    const sync = () => toTop.classList.toggle('is-visible', farDown && !nearEnd);
    new IntersectionObserver(([entry]) => {
      farDown = !entry.isIntersecting;
      sync();
    }).observe(marker('150vh'));
    const walls = document.querySelectorAll('.sponsor-wall');
    const end = walls[walls.length - 1] || document.querySelector('.footer');
    if (end) {
      new IntersectionObserver(([entry]) => {
        nearEnd = entry.isIntersecting && window.innerWidth <= 640;
        sync();
      }).observe(end);
    }
  }

  const spied = [...document.querySelectorAll('#site-nav a[href^="#"]')]
    .map(link => {
      const ids = [decodeURIComponent(link.hash.slice(1)), ...(link.dataset.spyExtra || '').split(/\s+/).filter(Boolean)];
      const sections = ids.map(id => document.getElementById(id)).filter(s => s && s.closest('main'));
      return [link, sections];
    })
    .filter(([, sections]) => sections.length);
  if (!spied.length) return;
  const inBand = new Set();
  const spy = new IntersectionObserver(entries => {
    for (const entry of entries) entry.isIntersecting ? inBand.add(entry.target) : inBand.delete(entry.target);
    let current = spied.find(([, sections]) => sections.some(s => inBand.has(s) && location.hash === '#' + s.id))
      || spied.find(([, sections]) => sections.some(s => inBand.has(s)));
    if (!current) {
      const firstTop = Math.min(...spied.flatMap(([, sections]) => sections.map(s => s.getBoundingClientRect().top)));
      if (firstTop <= window.innerHeight * .4) return;
    }
    for (const [link] of spied) {
      if (current && link === current[0]) link.setAttribute('aria-current', 'location');
      else link.removeAttribute('aria-current');
    }
  }, {rootMargin: '-38% 0px -58% 0px'});
  for (const [, sections] of spied) {
    for (const section of sections) spy.observe(section);
  }
})();

(() => {
  const scriptSrc = document.currentScript?.src;
  if (!scriptSrc) return;
  const endpoint = new URL('api/track', scriptSrc);
  document.addEventListener('click', event => {
    const link = event.target.closest?.('a[data-click-track]');
    if (!link) return;
    const key = link.dataset.clickTrack;
    if (!key) return;
    fetch(endpoint, {
      method: 'POST', keepalive: true, cache: 'no-store',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key })
    }).catch(() => {});
  }, true);
})();
