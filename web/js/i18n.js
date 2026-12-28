/* 国际化（i18n）运行时 —— 零依赖、两套语言（zh / en）。
 *
 * 三条约定（照做就不会乱）
 * ------------------------
 *  1. 字典是**扁平键**（"shelf.booksCount"），不嵌套对象 —— 查找只有一行。
 *  2. **代码里不放中文兜底**：缺键时 t() 返回键本身。漏翻的地方会在界面上
 *     直接显示成 "shelf.newChat"，一眼就能发现，而不是悄悄退回中文。
 *  3. 静态 DOM 用 data-i18n / data-i18n-title / data-i18n-placeholder 标记，
 *     applyStatic() 统一填充；JS 生成的文字一律走 t()。
 *
 * 为什么语言切换后整页 reload
 * --------------------------
 * 界面里大量文字是渲染时写进 DOM 的（书架、目录、批注清单……）。
 * 就地重绘要把每个模块的重绘入口都列一遍清单 —— 漏一个就残留一种语言。
 * reload 一次只花几十毫秒，是新会话打开时的正常代价。
 */

const LANG_KEY = 'acb.lang';
const SUPPORTED = ['zh', 'en'];

let current = 'zh';
let dict = {};
let flat = null;          // 已加载字典的缓存，避免重复 fetch

/** 把语言镜像进 cookie —— 后端靠它挑内置教程、合成组名和来源标签。
 *
 * localStorage 仍然是**主存储**（属于界面偏好）；cookie 只是给服务端看的
 * 一次投递。两者名字相同、值相同，避免出现"界面英文、教程中文"。
 * SameSite=Lax 足够：请求都是同源的，又不涉及跨站跳转。
 */
function syncCookie(l) {
  try {
    document.cookie = `${LANG_KEY}=${l}; Path=/; SameSite=Lax`;
  } catch (e) { /* 隐私模式下写 cookie 可能失败，界面照常工作 */ }
}

/** 浏览器偏好：中文 → zh，其余 → en。 */
function browserLang() {
  const nav = (navigator.languages && navigator.languages[0])
    || navigator.language || 'en';
  return /^zh\b/i.test(nav) ? 'zh' : 'en';
}

/** 已保存的选择优先；否则跟随浏览器。 */
export function detectLang() {
  try {
    const saved = localStorage.getItem(LANG_KEY);
    if (SUPPORTED.includes(saved)) return saved;
  } catch (e) { /* 隐私模式下 localStorage 可能不可用 */ }
  return browserLang();
}

export function lang() {
  return current;
}

export function isZh() {
  return current === 'zh';
}

async function load(l) {
  if (flat && flat.lang === l) return flat.dict;
  const res = await fetch(`/locales/${l}.json`, { cache: 'no-store' });
  if (!res.ok) throw new Error(`locales/${l}.json: HTTP ${res.status}`);
  const data = await res.json();
  flat = { lang: l, dict: data };
  return data;
}

/**
 * 启动时调用一次（main.js 顶层 await）。
 * 失败也不阻塞界面：dict 为空 → 静态标记保持 HTML 里的原文。
 */
export async function initI18n() {
  current = detectLang();
  syncCookie(current);
  document.documentElement.lang = current === 'zh' ? 'zh-CN' : 'en';
  try {
    dict = await load(current);
  } catch (e) {
    dict = {};
    console.warn('[i18n] failed to load the dictionary; leaving the UI untranslated', e);
  }
  return current;
}

/**
 * 取一条文案。`{name}` 占位符按 params 替换。
 * 缺键返回键本身 —— 见文件头的约定 2。
 */
export function t(key, params) {
  let s = dict[key];
  // 英文的单复数：带 `n` 参数时优先找 `key.one` / `key.other`。
  // 中文两份写成一样，所以对中文没有影响，也不用在调用处分支。
  if (s === undefined && params && typeof params.n === 'number') {
    const variant = `${key}.${params.n === 1 ? 'one' : 'other'}`;
    if (dict[variant] !== undefined) {
      s = dict[variant];
      key = variant;
    }
  }
  if (s === undefined) return key;
  if (params) {
    s = s.replace(/\{(\w+)\}/g, (m, k) => (
      params[k] === undefined ? m : String(params[k])
    ));
  }
  return s;
}

/** 字典里有没有这条文案 —— 错误码回退要用，t() 缺键会返回键名。 */
export function has(key) {
  return dict[key] !== undefined;
}

/** 切换语言并整页重载。 */
export function setLang(l) {
  if (!SUPPORTED.includes(l)) return;
  try { localStorage.setItem(LANG_KEY, l); } catch (e) { /* 忽略 */ }
  syncCookie(l);
  location.reload();
}

/** 数字按当前语言分组（12,345 / 12,345）。 */
export function fmtNumber(n) {
  return new Intl.NumberFormat(current === 'zh' ? 'zh-CN' : 'en-US').format(n);
}

/** 字数：「1.2 万字」/「12.3k chars」。和 shelf / 页脚共用同一口径。 */
export function fmtChars(n) {
  // 中文以「万」进位，英文以「k」进位 —— 两种语言的进位点不同，
  // 所以分支留在逻辑里，单位本身仍然来自字典。
  if (current === 'zh') {
    return n >= 10000
      ? t('fmt.tenThousand', { n: (n / 10000).toFixed(1) })
      : t('fmt.chars', { n });
  }
  return n >= 1000
    ? t('fmt.thousand', { n: (n / 1000).toFixed(1) })
    : t('fmt.chars', { n });
}

/**
 * 填充静态 DOM 上的翻译标记。
 * 只认纯文本元素 —— textContent 会清掉子节点，所以别用在含子元素的节点上。
 */
export function applyStatic(root = document) {
  root.querySelectorAll('[data-i18n]').forEach((el) => {
    el.textContent = t(el.dataset.i18n);
  });
  root.querySelectorAll('[data-i18n-title]').forEach((el) => {
    el.title = t(el.dataset.i18nTitle);
  });
  root.querySelectorAll('[data-i18n-placeholder]').forEach((el) => {
    el.placeholder = t(el.dataset.i18nPlaceholder);
  });
  root.querySelectorAll('[data-i18n-aria-label]').forEach((el) => {
    el.setAttribute('aria-label', t(el.dataset.i18nAriaLabel));
  });
}
