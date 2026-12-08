/* Interactive replay of a recorded CAN session.
 *
 * The recording is real output from the simulator: frames, sampled drive state and a list
 * of operator events. Everything on screen is derived from that data. Nothing here is
 * hand-animated, and nothing claims to be hardware.
 */
(() => {
  'use strict';

  const MAX_RPM = 3000;
  const ARC_LENGTH = 289;          // path length of the gauge arc in user units
  const LOG_ROWS = 60;
  const COMMAND_TIMEOUT_MS = 1000;
  const HEARTBEAT_TIMEOUT_MS = 1500;

  const DRIVE_STATES = ['stopped', 'running', 'fault', 'coast', 'safe stop'];
  const FAULTS = {
    0: 'no fault', 1: 'overcurrent', 2: 'overtemperature',
    3: 'command timeout', 4: 'emergency stop', 5: 'heartbeat lost',
  };
  const COLOURS = {
    ink: '#e6eaef', dim: '#94a1b2', faint: '#5d6b7d',
    amber: '#f5a524', teal: '#2dd4bf', red: '#fb7185', violet: '#a78bfa',
    grid: '#1a2028',
  };

  const el = {
    rpm: document.getElementById('rpm'),
    current: document.getElementById('current'),
    temp: document.getElementById('temp'),
    scan: document.getElementById('scan'),
    driveState: document.getElementById('drive-state'),
    faultChip: document.getElementById('fault-chip'),
    states: [...document.querySelectorAll('#states li')],
    gaugeFill: document.getElementById('gauge-fill'),
    gaugeNeedle: document.getElementById('gauge-needle'),
    gaugeTicks: document.getElementById('gauge-ticks'),
    wdCmd: document.getElementById('wd-cmd'),
    wdCmdVal: document.getElementById('wd-cmd-val'),
    wdHb: document.getElementById('wd-hb'),
    wdHbVal: document.getElementById('wd-hb-val'),
    trace: document.getElementById('trace'),
    markers: document.getElementById('markers'),
    clock: document.getElementById('clock'),
    play: document.getElementById('play'),
    restart: document.getElementById('restart'),
    scrub: document.getElementById('scrub'),
    speeds: [...document.querySelectorAll('.speeds button')],
    eventList: document.getElementById('event-list'),
    filters: document.getElementById('filters'),
    log: document.getElementById('log'),
  };

  let session = null;
  let messages = new Map();       // frame id -> { name, signals }
  let samples = [];
  let frames = [];
  let events = [];
  let derived = [];               // per sample: watchdog and bus load values
  let duration = 0;

  let now = 0;
  let playing = true;
  let speed = 1;
  let lastTick = 0;
  let lastLogKey = '';
  let hidden = new Set();
  let ctx = null;
  let traceWidth = 0;

  /* ---- loading ---------------------------------------------------------- */

  async function boot() {
    try {
      const response = await fetch('data/session.json');
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      session = await response.json();
    } catch (error) {
      document.getElementById('main').innerHTML =
        `<p style="color:#fb7185">Could not load the recording: ${error.message}. ` +
        `The page needs data/session.json next to it.</p>`;
      return;
    }

    for (const message of session.messages) messages.set(message.id, message);
    samples = session.samples;
    frames = session.frames;
    events = session.events;
    duration = session.meta.duration_ms;
    derived = derive();

    buildTicks();
    buildFilters();
    buildEvents();
    sizeCanvas();
    el.scrub.max = String(duration);
    bindControls();

    now = 0;
    lastTick = performance.now();
    apply();
    requestAnimationFrame(loop);
  }

  /* ---- derived data ----------------------------------------------------- */

  /* One pass over the frames, sampled alongside the status frames: how long since the last
   * speed command, how long since the last PLC heartbeat, and the recent frame rate. This
   * is what makes the watchdog bars live rather than decorative. */
  function derive() {
    const out = [];
    const heartbeatId = 0x010, commandId = 0x100;
    let lastCommand = -Infinity;
    let lastHeartbeat = -Infinity;
    let cursor = 0;
    const recent = [];

    for (const sample of samples) {
      const t = sample[0];
      while (cursor < frames.length && frames[cursor][0] <= t) {
        const frame = frames[cursor];
        if (frame[1] === commandId) lastCommand = frame[0];
        if (frame[1] === heartbeatId) lastHeartbeat = frame[0];
        recent.push(frame[0]);
        cursor += 1;
      }
      while (recent.length && recent[0] < t - 1000) recent.shift();
      out.push({
        sinceCommand: lastCommand === -Infinity ? Infinity : t - lastCommand,
        sinceHeartbeat: lastHeartbeat === -Infinity ? Infinity : t - lastHeartbeat,
        framesPerSecond: recent.length,
      });
    }
    return out;
  }

  function sampleAt(time) {
    let low = 0, high = samples.length - 1, best = 0;
    while (low <= high) {
      const mid = (low + high) >> 1;
      if (samples[mid][0] <= time) { best = mid; low = mid + 1; } else { high = mid - 1; }
    }
    return best;
  }

  /* ---- static bits ------------------------------------------------------ */

  /* The arc is a true semicircle: left end at 180 degrees, right end at 0, sweeping over
   * the top. Every angle on the gauge is derived from that one mapping so the ticks, the
   * needle and the coloured arc cannot drift apart. */
  function angleFor(rpm) {
    return Math.PI - (Math.max(0, Math.min(MAX_RPM, rpm)) / MAX_RPM) * Math.PI;
  }

  function buildTicks() {
    const parts = [];
    const cx = 120, cy = 150;
    for (let rpm = 0; rpm <= MAX_RPM; rpm += 500) {
      const angle = angleFor(rpm);
      const major = rpm % 1000 === 0;
      const outer = 92, inner = major ? 78 : 85;
      const x1 = cx + Math.cos(angle) * outer, y1 = cy - Math.sin(angle) * outer;
      const x2 = cx + Math.cos(angle) * inner, y2 = cy - Math.sin(angle) * inner;
      parts.push(`<line x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}"/>`);
      if (major) {
        const tx = cx + Math.cos(angle) * 65, ty = cy - Math.sin(angle) * 65;
        parts.push(`<text x="${tx.toFixed(1)}" y="${(ty + 3).toFixed(1)}">${rpm / 1000}k</text>`);
      }
    }
    el.gaugeTicks.innerHTML = parts.join('');
  }

  function buildFilters() {
    const order = [0x010, 0x020, 0x100, 0x101, 0x180, 0x200, 0x300];
    const present = session.messages.map(m => m.id)
      .sort((a, b) => order.indexOf(a) - order.indexOf(b));
    el.filters.innerHTML = present.map(id => {
      const message = messages.get(id);
      return `<button type="button" data-id="${id}" aria-pressed="true">${message.name}</button>`;
    }).join('');
    el.filters.addEventListener('click', event => {
      const button = event.target.closest('button');
      if (!button) return;
      const id = Number(button.dataset.id);
      if (hidden.has(id)) hidden.delete(id); else hidden.add(id);
      button.setAttribute('aria-pressed', hidden.has(id) ? 'false' : 'true');
      lastLogKey = '';
      renderLog(now);
    });
  }

  function buildEvents() {
    el.eventList.innerHTML = events.map((event, index) =>
      `<li tabindex="0" role="button" data-index="${index}"><span>${(event.t_ms / 1000).toFixed(2)}s</span>${event.label}</li>`
    ).join('');
    el.eventList.addEventListener('click', event => {
      const item = event.target.closest('li');
      if (item) seek(events[Number(item.dataset.index)].t_ms);
    });
    el.eventList.addEventListener('keydown', event => {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      const item = event.target.closest('li');
      if (!item) return;
      event.preventDefault();
      seek(events[Number(item.dataset.index)].t_ms);
    });

    const total = duration;
    el.markers.innerHTML = events.map(event =>
      `<i style="left:${(event.t_ms / total * 100).toFixed(3)}%"></i>`
    ).join('');
  }

  function bindControls() {
    el.play.addEventListener('click', () => {
      playing = !playing;
      el.play.textContent = playing ? 'Pause' : 'Play';
      lastTick = performance.now();
    });
    el.restart.addEventListener('click', () => seek(0));
    el.scrub.addEventListener('input', () => {
      playing = false;
      el.play.textContent = 'Play';
      now = Number(el.scrub.value);
      apply();
    });
    for (const button of el.speeds) {
      button.addEventListener('click', () => {
        speed = Number(button.dataset.speed);
        for (const other of el.speeds) {
          other.setAttribute('aria-pressed', other === button ? 'true' : 'false');
        }
      });
    }
  }

  function seek(timeMs) {
    now = Math.max(0, Math.min(duration, timeMs));
    apply();
  }

  /* ---- playback --------------------------------------------------------- */

  function loop(clock) {
    const delta = clock - lastTick;
    lastTick = clock;
    if (playing) {
      now += delta * speed;
      if (now >= duration) {
        now = duration;
        playing = false;
        el.play.textContent = 'Play';
      }
      apply();
    }
    requestAnimationFrame(loop);
  }

  function apply() {
    const index = sampleAt(now);
    const sample = samples[index];
    const extra = derived[index] || { sinceCommand: 0, sinceHeartbeat: 0, framesPerSecond: 0 };

    const rpm = sample[1];
    const current = sample[2];
    const temperature = sample[3];
    const driveState = sample[4];
    const fault = sample[5];
    const scan = sample[8];

    el.rpm.textContent = Math.round(rpm).toLocaleString('en-US');
    el.current.textContent = current.toFixed(1);
    el.temp.textContent = Math.round(temperature);
    el.scan.textContent = scan.toFixed(2);
    el.clock.textContent = `${(now / 1000).toFixed(2)} s`;

    const magnitude = Math.min(1, Math.abs(rpm) / MAX_RPM);
    el.gaugeFill.style.strokeDashoffset = String(ARC_LENGTH - ARC_LENGTH * magnitude);
    // The needle's far end is computed directly from the same angle mapping the ticks use.
    // No transform, no transform-origin, no reference box to disagree about.
    const needleAngle = angleFor(Math.abs(rpm));
    el.gaugeNeedle.setAttribute('x2', (120 + Math.cos(needleAngle) * 84).toFixed(2));
    el.gaugeNeedle.setAttribute('y2', (150 - Math.sin(needleAngle) * 84).toFixed(2));

    const stateName = DRIVE_STATES[driveState] || 'unknown';
    el.driveState.textContent = stateName;
    el.driveState.dataset.tone = driveState === 1 ? 'run' : (driveState === 2 ? 'fault' : 'stop');

    const faultName = FAULTS[fault] || `fault ${fault}`;
    // The chip sits in the PLC panel, so it has to say whose fault it is: the drive's,
    // as reported on the bus and reacted to by the program, not the program's own.
    el.faultChip.textContent = fault === 0 ? "drive: no fault" : `drive: ${faultName}`;
    el.faultChip.dataset.tone = fault === 0 ? '' : 'fault';

    const running = driveState === 1;
    const faulted = driveState === 2 || driveState === 3 || driveState === 4;
    for (const item of el.states) {
      const key = item.dataset.state;
      const active = (key === 'running' && running) || (key === 'fault' && faulted) ||
        (key === 'idle' && !running && !faulted);
      item.setAttribute('aria-current', active ? 'true' : 'false');
    }

    const commandLeft = Math.max(0, COMMAND_TIMEOUT_MS - extra.sinceCommand);
    const heartbeatLeft = Math.max(0, HEARTBEAT_TIMEOUT_MS - extra.sinceHeartbeat);
    const commandFraction = extra.sinceCommand === Infinity ? 0 : commandLeft / COMMAND_TIMEOUT_MS;
    const heartbeatFraction = extra.sinceHeartbeat === Infinity ? 0 : heartbeatLeft / HEARTBEAT_TIMEOUT_MS;
    el.wdCmd.style.transform = `scaleX(${commandFraction.toFixed(3)})`;
    el.wdHb.style.transform = `scaleX(${heartbeatFraction.toFixed(3)})`;
    el.wdCmd.dataset.low = commandFraction < 0.25 ? 'true' : 'false';
    el.wdHb.dataset.low = heartbeatFraction < 0.25 ? 'true' : 'false';
    el.wdCmdVal.textContent = extra.sinceCommand === Infinity
      ? 'quiet' : `${(commandLeft / 1000).toFixed(2)} s`;
    el.wdHbVal.textContent = extra.sinceHeartbeat === Infinity
      ? 'quiet' : `${(heartbeatLeft / 1000).toFixed(2)} s`;

    el.scrub.value = String(now);
    for (const item of el.eventList.children) {
      item.dataset.past = events[Number(item.dataset.index)].t_ms <= now ? 'true' : 'false';
    }

    drawTrace(now);
    renderLog(now);
  }

  /* ---- trace ------------------------------------------------------------ */

  function sizeCanvas() {
    const ratio = window.devicePixelRatio || 1;
    traceWidth = el.trace.clientWidth || 800;
    const height = 260;
    el.trace.width = Math.round(traceWidth * ratio);
    el.trace.height = Math.round(height * ratio);
    ctx = el.trace.getContext('2d');
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
  }

  function xOf(timeMs) {
    return (timeMs / duration) * traceWidth;
  }

  function yOf(rpm) {
    const height = 260;
    return height - 26 - (Math.max(0, Math.min(MAX_RPM, Math.abs(rpm))) / MAX_RPM) * (height - 46);
  }

  function drawTrace(timeMs) {
    if (!ctx) return;
    const width = traceWidth;
    const height = 260;
    ctx.clearRect(0, 0, width, height);

    ctx.strokeStyle = COLOURS.grid;
    ctx.fillStyle = COLOURS.faint;
    ctx.font = '10px ui-monospace, monospace';
    ctx.lineWidth = 1;
    for (let rpm = 0; rpm <= MAX_RPM; rpm += 1000) {
      const y = yOf(rpm);
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(width, y);
      ctx.stroke();
      ctx.fillText(`${rpm}`, 4, y - 4);
    }

    ctx.strokeStyle = 'rgba(167,139,250,.35)';
    for (const event of events) {
      const x = xOf(event.t_ms);
      ctx.beginPath();
      ctx.moveTo(x, 0);
      ctx.lineTo(x, height - 22);
      ctx.stroke();
    }

    const path = new Path2D();
    samples.forEach((sample, index) => {
      const x = xOf(sample[0]);
      const y = yOf(sample[1]);
      if (index === 0) path.moveTo(x, y); else path.lineTo(x, y);
    });

    // The whole recording, faint, so the shape of the session is visible ahead of the
    // playhead.
    ctx.strokeStyle = 'rgba(245,165,36,.22)';
    ctx.lineWidth = 1.5;
    ctx.stroke(path);

    ctx.save();
    ctx.beginPath();
    ctx.rect(0, 0, xOf(timeMs), height);
    ctx.clip();

    const area = new Path2D(path);
    area.lineTo(xOf(timeMs), height - 26);
    area.lineTo(0, height - 26);
    area.closePath();
    const gradient = ctx.createLinearGradient(0, 0, 0, height);
    gradient.addColorStop(0, 'rgba(245,165,36,.28)');
    gradient.addColorStop(1, 'rgba(245,165,36,0)');
    ctx.fillStyle = gradient;
    ctx.fill(area);

    ctx.strokeStyle = COLOURS.amber;
    ctx.lineWidth = 2;
    ctx.stroke(path);

    const index = sampleAt(timeMs);
    ctx.fillStyle = COLOURS.amber;
    ctx.beginPath();
    ctx.arc(xOf(samples[index][0]), yOf(samples[index][1]), 3.5, 0, Math.PI * 2);
    ctx.fill();
    ctx.restore();

    ctx.strokeStyle = 'rgba(230,234,239,.5)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(xOf(timeMs), 0);
    ctx.lineTo(xOf(timeMs), height - 22);
    ctx.stroke();

    ctx.fillStyle = COLOURS.faint;
    ctx.font = '10px ui-monospace, monospace';
    ctx.fillText('rpm', 4, height - 8);
    ctx.textAlign = 'right';
    ctx.fillText(`${(duration / 1000).toFixed(0)} s`, width - 4, height - 8);
    ctx.textAlign = 'left';
  }

  /* ---- frame log -------------------------------------------------------- */

  function kindOf(name) {
    if (name.startsWith('CMD')) return 'cmd';
    if (name === 'ESTOP_BROADCAST' || name === 'CMD_FAULT_RESET') return 'safety';
    if (name === 'NODE_HEARTBEAT') return 'hb';
    return 'status';
  }

  function renderLog(timeMs) {
    let last = -1;
    let low = 0, high = frames.length - 1;
    while (low <= high) {
      const mid = (low + high) >> 1;
      if (frames[mid][0] <= timeMs) { last = mid; low = mid + 1; } else { high = mid - 1; }
    }
    const key = `${last}|${[...hidden].join(',')}`;
    if (key === lastLogKey) return;
    lastLogKey = key;
    if (last < 0) { el.log.innerHTML = ''; return; }

    const rows = [];
    for (let index = last; index >= 0 && rows.length < LOG_ROWS; index -= 1) {
      const frame = frames[index];
      if (hidden.has(frame[1])) continue;
      rows.push(frame);
    }

    el.log.innerHTML = rows.map(frame => {
      const message = messages.get(frame[1]);
      if (!message) return '';
      const pairs = message.signals.map((name, offset) => {
        const value = frame[2 + offset];
        const shown = typeof value === 'number' && !Number.isInteger(value)
          ? value.toFixed(2) : value;
        return `${name}=<b>${shown}</b>`;
      }).join(' ');
      return `<div class="log__row">` +
        `<span class="t">${(frame[0] / 1000).toFixed(2)}s</span>` +
        `<span class="id">0x${frame[1].toString(16).toUpperCase().padStart(3, '0')}</span>` +
        `<span class="name" data-kind="${kindOf(message.name)}">${message.name}</span>` +
        `<span class="payload">${pairs}</span></div>`;
    }).join('');
  }

  /* ---- start ------------------------------------------------------------ */

  let resizeTimer = null;
  window.addEventListener('resize', () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      sizeCanvas();
      drawTrace(now);
    }, 120);
  });

  boot();
})();
