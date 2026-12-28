/* 后端错误的翻译层 —— 一处把 `{error, code, params}` 变成当前语言的一句话。
 *
 * 为什么单独一个模块
 * ------------------
 * 后端现在同时给三样东西（见 book/errors.py）：
 *
 *     error   中文兜底句（缺翻译、旧接口、日志、测试都靠它）
 *     code    稳定错误码，如 "settings.base_url_scheme"
 *     params  插值参数，如 { max: 200 }
 *
 * 界面里每一处 `data.error` 都应该经过 apiError()，而不是直接拿来显示 ——
 * 否则英文界面会突然冒出中文。**找不到翻译就退回中文原句**，永远不显示
 * 光秃秃的键名。
 *
 * 字段名（接口地址 / 模型名 / API key）用 `field.*` 单独翻：同一句话里
 * 可能缺任意几项，前端把它们拼进 `{fields}`。
 */

import { t, has } from './i18n.js?v=5';

//: 后端发来的稳定字段名 → locale 键。
//:
//: 写成一张静态表而不是在 t() 里拼接前缀：i18n_check 按字面量检查键是否
//: 存在，拼接出来的半个键会被误报成「引用了不存在的键」。
const FIELD_KEYS = {
  base_url: 'field.base_url',
  model: 'field.model',
  api_key: 'field.api_key',
  provider: 'field.provider',
  timeout: 'field.timeout',
};

function fieldName(key) {
  return t(FIELD_KEYS[key] || key);
}

/** 把后端返回的错误对象翻成当前语言。 */
export function apiError(data, fallbackKey = 'err.http') {
  if (!data) return t(fallbackKey);

  const params = { ...(data.params || {}) };

  // `fields` 是稳定键数组（base_url / model / api_key），翻成界面语言后
  // 用当前语言的分隔符拼起来。
  if (Array.isArray(params.fields)) {
    const sep = t('fmt.listSep');
    params.fields = params.fields.map(fieldName).join(sep);
  }
  if (typeof params.field === 'string' && params.field) {
    params.field = fieldName(params.field);
  }

  const key = data.code ? 'err.' + data.code : '';
  if (key && has(key)) return t(key, params);
  return data.error || t(fallbackKey);
}

/** 包装一个已经 throw 出来的 Error（它可能带着 code / params）。 */
export function errorText(err, fallbackKey = 'err.http') {
  if (err && (err.code || err.params)) return apiError(err, fallbackKey);
  return (err && err.message) || t(fallbackKey);
}
