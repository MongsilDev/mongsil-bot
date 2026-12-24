const csrf = document.querySelector('meta[name="csrf"]')?.content;

// 좁은 화면의 가로 메뉴에서 현재 항목이 화면 밖에 있지 않게 함
document.querySelector('.side [aria-current]')?.scrollIntoView({ block: 'nearest', inline: 'center' });

const settingsUrl = document.querySelector('[data-settings-url]')?.dataset.settingsUrl;

const failText = (e) => (e instanceof TypeError ? '서버에 연결하지 못했습니다. 잠시 후 다시 시도해주세요.' : e.message);

// kind는 ok, error. 저장 완료만 잠시 뒤 지움
const showState = (el, text, kind = 'ok') => {
  const box = el.closest('[data-setting]')?.querySelector('.save-state');
  if (!box) return;
  clearTimeout(box.timer);
  box.textContent = text.split(/(?<=[.?!])\s+/).join('\n');
  box.dataset.kind = kind;
  if (kind === 'ok' && text) box.timer = setTimeout(() => { box.textContent = ''; }, 2400);
};

const addChange = (entry) => {
  const list = document.querySelector('.changes');
  if (!entry || !list) return;
  const li = document.createElement('li');
  const p = document.createElement('p');
  const meta = document.createElement('span');
  p.textContent = entry.text;
  meta.className = 'change-meta';
  meta.textContent = entry.meta;
  li.append(p, meta);
  list.prepend(li);
  list.hidden = false;
  document.querySelector('.changes-empty')?.remove();
  // 넘친 줄은 접힌 이전 기록으로 옮김. 접힌 목록이 없으면 새로고침 전까지 그대로 둠
  const older = document.querySelector('.more');
  if (!older) return;
  const rest = older.querySelector('.changes');
  while (list.children.length > Number(list.dataset.limit)) rest.prepend(list.lastElementChild);
  while (list.children.length + rest.children.length > 15) rest.lastElementChild.remove();
  older.querySelector('summary span').textContent = rest.children.length;
};

const send = async (url, payload) => {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
    body: JSON.stringify(payload),
  });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(body.error || '저장하지 못했습니다. 새로고침한 뒤 다시 시도해주세요.');
  addChange(body.entry);
  return body;
};

// 뒤로 가기로 돌아온 화면은 저장 전 값일 수 있어 새로 받음. 입력하던 글이 있으면 그대로 둠
if (settingsUrl) {
  addEventListener('pageshow', (e) => {
    const back = e.persisted || performance.getEntriesByType('navigation')[0]?.type === 'back_forward';
    if (back && !document.querySelector('[data-text] button:not(:disabled)')) location.reload();
  });
}

for (const sw of document.querySelectorAll('.switch[data-url]')) {
  sw.addEventListener('click', async () => {
    if (sw.getAttribute('aria-busy') === 'true') return;
    const next = sw.getAttribute('aria-checked') !== 'true';
    sw.setAttribute('aria-checked', String(next));
    sw.setAttribute('aria-busy', 'true');
    showState(sw, '');
    try {
      const body = await send(sw.dataset.url, { enabled: next });
      sw.setAttribute('aria-checked', String(body.enabled));
      showState(sw, body.enabled ? '켜짐' : '꺼짐');
    } catch (e) {
      sw.setAttribute('aria-checked', String(!next));
      showState(sw, failText(e), 'error');
    } finally {
      sw.removeAttribute('aria-busy');
    }
  });
}

for (const select of document.querySelectorAll('select[data-key]')) {
  select.dataset.saved = select.value;
  select.addEventListener('change', async () => {
    const focused = document.activeElement === select;
    select.disabled = true;
    showState(select, '');
    try {
      await send(settingsUrl, { key: select.dataset.key, value: select.value });
      select.dataset.saved = select.value;
      showState(select, '저장됨');
      if (select.dataset.key !== 'cut_hour') select.closest('.setting').querySelector('.notice-channel')?.remove();
      if (select.dataset.key === 'alert_cut') {
        const hour = select.closest('.controls').querySelector('[data-key="cut_hour"]');
        hour.disabled = select.value === '0';
      }
      if (select.dataset.key === 'welcome_channel') select.closest('.setting').querySelector('.text-setting').hidden = select.value === '0';
    } catch (e) {
      select.value = select.dataset.saved;
      showState(select, failText(e), 'error');
    } finally {
      select.disabled = select.dataset.key === 'cut_hour' && select.closest('.controls').querySelector('[data-key="alert_cut"]').value === '0';
      // 비활성화로 풀린 포커스 복원
      if (focused && document.activeElement === document.body) select.focus({ preventScroll: true });
    }
  });
}

for (const box of document.querySelectorAll('[data-text]')) {
  const area = box.querySelector('textarea');
  const save = box.querySelector('button');
  let saved = area.value;
  area.addEventListener('input', () => {
    save.disabled = area.value === saved;
    showState(box, '');
  });
  save.addEventListener('click', async () => {
    save.disabled = true;
    const sent = area.value;
    try {
      await send(settingsUrl, { key: box.dataset.text, value: sent });
      saved = sent;
      // 저장하는 동안 고친 내용이 있으면 버튼을 다시 활성화
      save.disabled = area.value === saved;
      showState(box, '저장됨');
    } catch (e) {
      save.disabled = false;
      showState(box, failText(e), 'error');
    }
  });
}

for (const scope of document.querySelectorAll('[data-scope]')) {
  const picker = scope.querySelector('.picker');
  const save = scope.querySelector('.picker-save');
  const count = scope.querySelector('.picker-count');
  const boxes = [...scope.querySelectorAll('.pick input')];
  const radios = [...scope.querySelectorAll('input[type="radio"]')];
  const chosen = () => boxes.filter((b) => b.checked).map((b) => b.value);
  const mode = () => radios.find((r) => r.checked).value;
  const plain = (m) => m === 'all' || m === 'off';
  const kept = Number(scope.dataset.kept);
  let saved = { mode: mode(), channels: chosen().join() };

  const refresh = () => {
    const n = chosen().length + kept;
    count.textContent = n ? `선택한 채널 ${n}개` : '채널을 선택해주세요';
    save.disabled = busy || !n || (mode() === saved.mode && chosen().join() === saved.channels);
  };

  let busy = false;
  let again = false;
  // 저장하는 동안 방식을 바꾸면 끝난 뒤 한 번 더 보냄. 나란히 보내면 먼저 고른 값이 나중에 저장될 수 있음
  const commit = async () => {
    save.disabled = true;
    again = busy;
    if (busy) return;
    busy = true;
    showState(scope, '');
    const sent = { mode: mode(), channels: chosen() };
    try {
      const { picked } = await send(settingsUrl, { key: scope.dataset.scope, value: sent, shown: saved.channels.split(',').filter(Boolean) });
      // 화면을 연 뒤 다른 곳에서 바뀐 채널을 반영. 저장하는 동안 바꾼 선택은 그대로 둠
      const untouched = chosen().join() === sent.channels.join();
      if (untouched) for (const b of boxes) b.checked = picked.includes(b.value);
      saved = { mode: sent.mode, channels: (untouched ? chosen() : sent.channels).join() };
      showState(scope, '저장됨');
    } catch (e) {
      again = false;
      // 화면이 저장된 값과 다르게 남지 않게 되돌림
      const keep = saved.channels.split(',');
      for (const r of radios) r.checked = r.value === saved.mode;
      for (const b of boxes) b.checked = keep.includes(b.value);
      picker.hidden = plain(saved.mode);
      showState(scope, failText(e), 'error');
    }
    busy = false;
    refresh();
    if (again) commit();
  };

  for (const radio of radios) {
    radio.addEventListener('change', () => {
      picker.hidden = plain(mode());
      refresh();
      // 봇 권한이 없는 채널이 남아 있으면 저장이 거부되므로 켤 때는 채널을 확인한 뒤 저장
      if (plain(mode()) || (saved.mode !== 'off' && chosen().length + kept)) commit();
      else showState(scope, '');
    });
  }
  for (const box of boxes) {
    box.addEventListener('change', () => {
      refresh();
      if (!save.disabled) showState(scope, '');
    });
  }
  save.addEventListener('click', commit);

  const filter = scope.querySelector('.picker-filter');
  filter.addEventListener('input', () => {
    const q = filter.value.trim().toLowerCase();
    for (const group of scope.querySelectorAll('.picker-group')) {
      let any = false;
      for (const pick of group.querySelectorAll('.pick')) {
        pick.hidden = q && !pick.dataset.name.includes(q);
        any ||= !pick.hidden;
      }
      group.hidden = !any;
    }
  });
  refresh();
}

for (const pick of document.querySelectorAll('[data-roles]')) {
  const limit = Number(pick.dataset.limit);
  const menu = pick.querySelector('.role-add');
  const boxes = [...pick.querySelectorAll('.role-opt input')];
  const chosen = () => boxes.filter((b) => b.checked).map((b) => b.value);
  let saved = chosen();

  const draw = () => {
    for (const chip of pick.querySelectorAll('.role-chip')) chip.remove();
    const full = chosen().length >= limit;
    for (const box of boxes) {
      box.disabled = 'locked' in box.dataset || (full && !box.checked);
      if (!box.checked) continue;
      const row = box.closest('.role-opt');
      const chip = document.createElement('span');
      const name = document.createElement('span');
      const remove = document.createElement('button');
      chip.className = 'role-chip';
      name.textContent = row.querySelector('span').textContent;
      remove.type = 'button';
      remove.setAttribute('aria-label', `${name.textContent} 빼기`);
      remove.innerHTML = '<svg width="10" height="10" viewBox="0 0 10 10" aria-hidden="true"><path d="M2 2l6 6M8 2l-6 6" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>';
      remove.addEventListener('click', () => {
        box.checked = false;
        menu.querySelector('summary').focus();
        commit();
      });
      chip.append(row.querySelector('i').cloneNode(), name, remove);
      menu.before(chip);
    }
  };

  let busy = false;
  let again = false;
  // 저장하는 동안 고른 것은 끝난 뒤 한 번 더 보냄. 체크박스를 잠그면 키보드 포커스를 잃음
  const commit = async () => {
    draw();
    again = busy;
    if (busy) return;
    busy = true;
    do {
      again = false;
      const want = chosen();
      showState(pick, '');
      try {
        const { picked } = await send(settingsUrl, { key: 'join_roles', value: want, shown: saved });
        saved = want;
        if (chosen().join() === want.join()) {
          for (const box of boxes) box.checked = picked.includes(box.value);
          saved = chosen();
          draw();
        }
        showState(pick, '저장됨');
      } catch (e) {
        again = false;
        for (const box of boxes) box.checked = saved.includes(box.value);
        showState(pick, failText(e), 'error');
      }
    } while (again);
    busy = false;
    // 뺀 역할이 고를 수 없는 역할이면 다시 고르지 못하게 잠금
    for (const box of boxes) {
      const row = box.closest('.role-opt');
      if (!box.checked && row.querySelector('small')) {
        box.dataset.locked = '';
        row.classList.add('is-locked');
      }
    }
    draw();
  };

  for (const box of boxes) box.addEventListener('change', commit);
  draw();
}

for (const plot of document.querySelectorAll('.plot')) {
  const cols = [...plot.querySelectorAll('.col')];
  const tip = plot.querySelector('.tip');
  let current = -1;

  const show = (i) => {
    if (current >= 0) cols[current].classList.remove('active');
    current = i;
    const col = cols[i];
    col.classList.add('active');
    tip.querySelector('strong').textContent = col.dataset.value;
    tip.querySelector('span').textContent = col.dataset.label;
    tip.hidden = false;
    const center = col.offsetLeft + col.offsetWidth / 2;
    const half = tip.offsetWidth / 2;
    tip.style.left = `${Math.min(Math.max(center, half), plot.offsetWidth - half)}px`;
  };
  const hide = () => {
    if (current >= 0) cols[current].classList.remove('active');
    current = -1;
    tip.hidden = true;
  };

  plot.addEventListener('pointermove', (e) => {
    const x = e.clientX - plot.getBoundingClientRect().left;
    const i = Math.min(cols.length - 1, Math.max(0, Math.floor((x / plot.offsetWidth) * cols.length)));
    if (i !== current) show(i);
  });
  plot.addEventListener('pointerleave', hide);
  plot.addEventListener('focus', () => show(cols.length - 1));
  plot.addEventListener('blur', hide);
  plot.addEventListener('keydown', (e) => {
    if (e.key === 'ArrowLeft' && current > 0) show(current - 1);
    else if (e.key === 'ArrowRight' && current < cols.length - 1) show(current + 1);
    else if (e.key === 'Home') show(0);
    else if (e.key === 'End') show(cols.length - 1);
    else return;
    e.preventDefault();
  });
}

for (const menu of document.querySelectorAll('.account, .role-add')) {
  document.addEventListener('click', (e) => {
    if (menu.open && !menu.contains(e.target)) menu.open = false;
  });
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' || !menu.open) return;
    menu.open = false;
    menu.querySelector('summary').focus();
  });
}

for (const list of document.querySelectorAll('[role="tablist"]')) {
  const tabs = [...list.querySelectorAll('[role="tab"]')];
  // 넓은 화면에서 세로로 놓이는 명령어 목록만 위아래 방향키 사용
  const vertical = list.matches('.cmd-tabs');
  const select = (tab, focus) => {
    for (const t of tabs) {
      const on = t === tab;
      t.setAttribute('aria-selected', String(on));
      t.tabIndex = on ? 0 : -1;
      document.getElementById(t.getAttribute('aria-controls')).hidden = !on;
    }
    if (focus) tab.focus();
    if (vertical) tab.scrollIntoView({ block: 'nearest', inline: 'nearest', behavior: 'instant' });
  };
  list.addEventListener('click', (e) => {
    const tab = e.target.closest('[role="tab"]');
    if (tab) select(tab, false);
  });
  list.addEventListener('keydown', (e) => {
    const i = tabs.indexOf(document.activeElement);
    const moves = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabs.length - 1 };
    if (vertical) Object.assign(moves, { ArrowDown: i + 1, ArrowUp: i - 1 });
    const next = moves[e.key];
    if (i < 0 || next === undefined) return;
    e.preventDefault();
    select(tabs[(next + tabs.length) % tabs.length], true);
  });
}

const filter = document.querySelector('input[data-filter]');
if (filter) {
  const items = [...document.querySelectorAll(filter.dataset.filter)];
  const empty = document.getElementById('filter-empty');
  filter.addEventListener('input', () => {
    const q = filter.value.trim().toLowerCase();
    let shown = 0;
    for (const item of items) {
      const match = !q || item.dataset.name.includes(q);
      item.hidden = !match;
      shown += match;
    }
    for (const block of document.querySelectorAll('.block')) {
      block.hidden = q && !block.querySelector('.guild-item:not([hidden])');
    }
    empty.hidden = shown > 0;
  });
}
