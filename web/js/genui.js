/* ChatGPT 组件 DSL（GenUI / DIL）渲染器 —— 零依赖、无 eval。
 *
 * 为什么不用 iframe / new Function
 * -------------------------------
 * 这些标记来自**模型输出**，属于不可信输入。本模块只做两件事：
 *   1. 把标记解析成 AST；
 *   2. 用一个**受限求值器**算表达式（白名单：字面量、成员访问、调用、
 *      算术/比较/逻辑、三元、箭头函数）。
 * 模型代码永远不会交给 JS 引擎执行，所以不需要沙箱 iframe，也不会
 * 拿到 window / document / fetch。
 *
 * 渲染在父页面里做，因此可以直接复用 md.js 的 Markdown / KaTeX /
 * Mermaid，批注和进度条也能继续工作（它们依赖 DOM textContent）。
 *
 * 兜底：解析失败 / 没有闭合标签时返回 ok:false，由 md.js 退回原文转义
 * —— 宁可看到源码，也绝不静默丢内容。
 */

import { t } from './i18n.js?v=5';

//: 这些标签才算「组件开始」。普通 HTML（<div>、<span>…）不触发解析，
//: 避免把用户正文里的 HTML 片段误当成组件。
const KNOWN_TAGS = new Set([
  'box', 'row', 'grid', 'grid-item', 'spacer', 'divider',
  'title', 'text', 'caption', 'badge', 'icon',
  'button', 'slider', 'radio-group', 'radio', 'segmented-control',
  'input', 'textarea', 'AsyncImage', 'AsyncImageGroup', 'Chart',
  'CodeBlock', 'Link', 'Cite', 'Entity', 'FileCite', 'list', 'list-item',
]);

export function isWidgetStart(line) {
  const s = String(line || '').trimStart();
  if (/^\{@body\b/.test(s) || /^\{#if\b/.test(s) || /^\{#each\b/.test(s)) {
    return true;
  }
  const m = s.match(/^<([A-Za-z][\w-]*)\b/);
  return Boolean(m && KNOWN_TAGS.has(m[1]));
}

// ── 词法 / 解析 ──────────────────────────────────────────────────────

function readBraced(src, start) {
  // src[start] === '{'；返回 {content, end}。字符串里的括号不计数。
  let depth = 0;
  let quote = '';
  let esc = false;
  for (let i = start; i < src.length; i++) {
    const c = src[i];
    if (quote) {
      if (esc) esc = false;
      else if (c === '\\') esc = true;
      else if (c === quote) quote = '';
      continue;
    }
    if (c === '"' || c === "'" || c === '`') { quote = c; continue; }
    if (c === '{') depth++;
    else if (c === '}') {
      depth--;
      if (depth === 0) {
        return { content: src.slice(start + 1, i), end: i + 1 };
      }
    }
  }
  return null;
}

function latexBrace(prefix, inMath) {
  if (!inMath) return false;
  const p = prefix.slice(-48);
  // \frac{…} / \sqrt{…} / ^{…} / _{…} / 紧跟另一个 } 的花括号都是 LaTeX 分组
  if (/\\[A-Za-z]+$/.test(p)) return true;
  if (/[\\^_{}]$/.test(p)) return true;
  return false;
}

function dedent(text) {
  const lines = String(text).replace(/\r\n?/g, '\n').split('\n');
  let min = Infinity;
  for (const line of lines) {
    if (!line.trim()) continue;
    const n = line.match(/^[ \t]*/)[0].length;
    if (n < min) min = n;
  }
  if (!Number.isFinite(min)) min = 0;
  return lines.map((l) => l.slice(min)).join('\n')
    .replace(/^\n+/, '').replace(/\n+$/, '');
}

class Parser {
  constructor(src) {
    this.s = String(src || '');
    this.i = 0;
  }

  skipBlank() {
    while (this.i < this.s.length) {
      const c = this.s[this.i];
      if (c === ' ' || c === '\t' || c === '\n' || c === '\r') this.i++;
      else break;
    }
  }

  atWidgetStart() {
    const s = this.s.slice(this.i, this.i + 8);
    if (/^\{@body\b/.test(s) || /^\{#if\b/.test(s) || /^\{#each\b/.test(s)) {
      return true;
    }
    const m = this.s.slice(this.i).match(/^<([A-Za-z][\w-]*)\b/);
    return Boolean(m && KNOWN_TAGS.has(m[1]));
  }

  parse() {
    this.skipBlank();
    const nodes = [];
    while (this.i < this.s.length) {
      this.skipBlank();
      if (!this.atWidgetStart()) break;
      const node = this.parseNode(true);
      if (!node) return { ok: false, error: 'node' };
      nodes.push(node);
    }
    if (!nodes.length) return { ok: false, error: 'empty' };
    return { ok: true, nodes, consumed: this.i };
  }

  parseNode(top) {
    const s = this.s;
    if (s.startsWith('{@body', this.i)) return this.parseDecl();
    if (s.startsWith('{#if', this.i)) return this.parseIf();
    if (s.startsWith('{#each', this.i)) return this.parseEach();
    // 组件里的围栏代码块整段当原文：代码里的 < / { 不能当组件语法。
    if (s.startsWith('```', this.i) || s.startsWith('~~~', this.i)) {
      const ls = s.lastIndexOf('\n', this.i - 1) + 1;
      if (!s.slice(ls, this.i).trim()) {
        const fence = this.parseFence();
        if (fence) return fence;
      }
    }
    if (s[this.i] === '<') {
      if (s[this.i + 1] === '/') return null;
      return this.parseElement();
    }
    if (!top) return this.parseText();
    return null;
  }

  parseFence() {
    const mark = this.s.slice(this.i, this.i + 3);
    const end = this.s.indexOf(mark, this.i + 3);
    if (end < 0) return null;
    const raw = this.s.slice(this.i, end + 3);
    this.i = end + 3;
    return { type: 'text', template: raw, exprs: [] };
  }

  braced() {
    const got = readBraced(this.s, this.i);
    if (!got) return null;
    this.i = got.end;
    return got.content;
  }

  parseDecl() {
    const content = this.braced();
    if (content == null) return null;
    const body = content.replace(/^@body\b/, '').trim();
    let m = body.match(
      /^const\s*\[\s*([\w$]+)\s*,\s*([\w$]+)\s*\]\s*=\s*([\s\S]+)$/);
    if (m) {
      return { type: 'decl', state: true, names: [m[1], m[2]],
               init: parseExpr(m[3]) };
    }
    m = body.match(/^const\s+([\w$]+)\s*=\s*([\s\S]+)$/);
    if (m) {
      return { type: 'decl', state: false, names: [m[1]],
               init: parseExpr(m[2]) };
    }
    return { type: 'decl', state: false, names: [], init: null, raw: body };
  }

  parseIf() {
    const content = this.braced();
    if (content == null || !content.startsWith('#if')) return null;
    const branches = [];
    let test = parseExpr(content.slice(3));
    if (!test) return null;
    branches.push({ test, children: this.parseChildren(['{:else', '{/if}']) });
    while (this.i < this.s.length) {
      if (this.s.startsWith('{:else if', this.i)) {
        const c = this.braced();
        test = parseExpr(c.slice(':else if'.length));
        if (!test) return null;
        branches.push({ test,
                        children: this.parseChildren(['{:else', '{/if}']) });
        continue;
      }
      if (this.s.startsWith('{:else}', this.i)) {
        this.i += '{:else}'.length;
        branches.push({ test: null,
                        children: this.parseChildren(['{/if}']) });
        break;
      }
      break;
    }
    if (!this.s.startsWith('{/if}', this.i)) return null;
    this.i += '{/if}'.length;
    return { type: 'if', branches };
  }

  parseEach() {
    const content = this.braced();
    if (content == null || !content.startsWith('#each')) return null;
    const rest = content.slice('#each'.length).trim();
    const m = rest.match(
      /^([\s\S]+?)\s+as\s+([\w$]+)(?:\s*,\s*([\w$]+))?\s*$/);
    if (!m) return null;
    const expr = parseExpr(m[1]);
    if (!expr) return null;
    const children = this.parseChildren(['{/each}']);
    if (!this.s.startsWith('{/each}', this.i)) return null;
    this.i += '{/each}'.length;
    return { type: 'each', expr, item: m[2], index: m[3] || '',
             children };
  }

  parseChildren(stops) {
    const nodes = [];
    while (this.i < this.s.length) {
      if (stops.some((st) => this.s.startsWith(st, this.i))) break;
      if (this.s[this.i] === '<' && this.s[this.i + 1] === '/') break;
      const node = this.parseNode(false);
      if (node === null) break;
      if (node.type === 'text' && !node.template.trim()) continue;
      nodes.push(node);
    }
    return nodes;
  }

  parseElement() {
    const s = this.s;
    this.i++;                                   // '<'
    const m = s.slice(this.i).match(/^([A-Za-z][\w-]*)/);
    if (!m) return null;
    const tag = m[1];
    this.i += tag.length;
    const attrs = [];
    let selfClose = false;
    while (this.i < s.length) {
      while (/\s/.test(s[this.i] || '')) this.i++;
      if (s.startsWith('/>', this.i)) { this.i += 2; selfClose = true; break; }
      if (s[this.i] === '>') { this.i++; break; }
      const nm = s.slice(this.i).match(/^([A-Za-z_][\w:.-]*)/);
      if (!nm) return null;
      const name = nm[1];
      this.i += name.length;
      while (/\s/.test(s[this.i] || '')) this.i++;
      let value = true;
      if (s[this.i] === '=') {
        this.i++;
        while (/\s/.test(s[this.i] || '')) this.i++;
        if (s[this.i] === '"' || s[this.i] === "'") {
          const q = s[this.i++];
          let out = '';
          while (this.i < s.length && s[this.i] !== q) {
            if (s[this.i] === '\\' && this.i + 1 < s.length) {
              out += s[this.i + 1];
              this.i += 2;
            } else {
              out += s[this.i++];
            }
          }
          if (s[this.i] !== q) return null;
          this.i++;
          value = out;
        } else if (s[this.i] === '{') {
          const got = readBraced(s, this.i);
          if (!got) return null;
          this.i = got.end;
          value = parseExpr(got.content);
          if (!value) return null;
        } else {
          const bare = s.slice(this.i).match(/^[^\s/>]+/);
          if (!bare) return null;
          this.i += bare[0].length;
          value = bare[0];
        }
      }
      attrs.push({ name, value });
    }
    if (selfClose) return { type: 'element', tag, attrs, children: [] };

    // CodeBlock 的子节点是**原文**，里面可能有 {…} / ** 等 Markdown，
    // 不能按组件语法解析。
    if (tag === 'CodeBlock') {
      const end = s.indexOf('</CodeBlock>', this.i);
      if (end < 0) return null;
      const raw = s.slice(this.i, end);
      this.i = end + '</CodeBlock>'.length;
      return { type: 'element', tag, attrs, children: [], raw };
    }

    const children = [];
    while (this.i < s.length) {
      if (s.startsWith(`</${tag}>`, this.i)) {
        this.i += tag.length + 3;
        return { type: 'element', tag, attrs, children };
      }
      if (s.startsWith('</', this.i)) return null;
      const node = this.parseNode(false);
      if (node === null) return null;
      if (node.type === 'text' && !node.template.trim()) continue;
      children.push(node);
    }
    return null;
  }

  parseText() {
    const s = this.s;
    const parts = [];
    let buf = '';
    let inMath = false;
    let inCode = false;
    const flush = () => {
      if (buf) { parts.push({ str: buf }); buf = ''; }
    };
    while (this.i < s.length) {
      const c = s[this.i];
      // 行首围栏交给 parseFence；行内反引号里的 < / { 不是组件语法。
      if (c === '`') {
        if (!inCode && s.startsWith('```', this.i)) {
          const ls = s.lastIndexOf('\n', this.i - 1) + 1;
          if (!s.slice(ls, this.i).trim()) break;
        }
        inCode = !inCode;
        buf += c;
        this.i++;
        continue;
      }
      if (inCode) { buf += c; this.i++; continue; }
      if (c === '~' && s.startsWith('~~~', this.i)) {
        const ls = s.lastIndexOf('\n', this.i - 1) + 1;
        if (!s.slice(ls, this.i).trim()) break;
      }
      if (c === '<') break;
      if (c === '{') {
        if (s.startsWith('{@body', this.i) || s.startsWith('{#if', this.i)
            || s.startsWith('{#each', this.i) || s.startsWith('{:',
              this.i) || s.startsWith('{/', this.i)) {
          break;
        }
        const got = readBraced(s, this.i);
        if (!got) { buf += c; this.i++; continue; }
        if (latexBrace(buf, inMath)) {
          buf += s.slice(this.i, got.end);
          this.i = got.end;
          continue;
        }
        const expr = parseExpr(got.content);
        if (!expr) {
          buf += s.slice(this.i, got.end);
          this.i = got.end;
          continue;
        }
        flush();
        parts.push({ expr });
        this.i = got.end;
        continue;
      }
      // 记录是否处在 \[ … \] / \( … \) / $$ … $$ 中
      if (c === '\\' && (s[this.i + 1] === '[' || s[this.i + 1] === ']'
          || s[this.i + 1] === '(' || s[this.i + 1] === ')')) {
        inMath = !inMath;
        buf += s.slice(this.i, this.i + 2);
        this.i += 2;
        continue;
      }
      if (c === '$' && s[this.i + 1] === '$') {
        inMath = !inMath;
        buf += '$$';
        this.i += 2;
        continue;
      }
      buf += c;
      this.i++;
    }
    flush();
    if (!parts.length) return null;
    // 把字符串段和表达式段压成一个模板：\u0000N\u0000 是表达式占位。
    let template = '';
    const exprs = [];
    for (const p of parts) {
      if (p.str != null) template += p.str;
      else {
        template += `\u0000${exprs.length}\u0000`;
        exprs.push(p.expr);
      }
    }
    return { type: 'text', template: dedent(template), exprs };
  }
}

export function parseWidget(src) {
  try {
    return new Parser(src).parse();
  } catch (e) {
    return { ok: false, error: String(e && e.message || e) };
  }
}

// ── 表达式：Pratt 解析器 ──────────────────────────────────────────────

const BIN_PREC = {
  '||': 1, '&&': 2,
  '===': 3, '!==': 3, '==': 3, '!=': 3,
  '<': 4, '<=': 4, '>': 4, '>=': 4,
  '+': 5, '-': 5,
  '*': 6, '/': 6, '%': 6,
};

function tokenize(src) {
  const out = [];
  let i = 0;
  const s = String(src || '');
  while (i < s.length) {
    const c = s[i];
    if (/\s/.test(c)) { i++; continue; }
    if (c === '"' || c === "'" || c === '`') {
      const q = c;
      let v = '';
      i++;
      while (i < s.length && s[i] !== q) {
        if (s[i] === '\\' && i + 1 < s.length) {
          const n = s[i + 1];
          v += n === 'n' ? '\n' : n === 't' ? '\t' : n;
          i += 2;
        } else v += s[i++];
      }
      if (s[i] !== q) return null;
      i++;
      out.push({ t: 'str', v });
      continue;
    }
    if (/[0-9]/.test(c) || (c === '.' && /[0-9]/.test(s[i + 1]))) {
      const m = s.slice(i).match(/^\d*\.?\d+(?:[eE][+-]?\d+)?/);
      out.push({ t: 'num', v: Number(m[0]) });
      i += m[0].length;
      continue;
    }
    if (/[A-Za-z_$]/.test(c)) {
      const m = s.slice(i).match(/^[A-Za-z_$][\w$]*/);
      out.push({ t: 'id', v: m[0] });
      i += m[0].length;
      continue;
    }
    const three = s.slice(i, i + 3);
    if (three === '===' || three === '!==' || three === '...') {
      out.push({ t: 'p', v: three });
      i += 3;
      continue;
    }
    const two = s.slice(i, i + 2);
    if (['==', '!=', '<=', '>=', '&&', '||', '=>', '?.', '++', '--']
        .includes(two)) {
      out.push({ t: 'p', v: two });
      i += 2;
      continue;
    }
    if ('+-*/%()[]{}.,?:<>!=;'.includes(c)) {
      out.push({ t: 'p', v: c });
      i++;
      continue;
    }
    return null;
  }
  out.push({ t: 'eof', v: '' });
  return out;
}

class ExprParser {
  constructor(tokens) {
    this.t = tokens;
    this.i = 0;
  }

  peek(v) { return this.t[this.i].v === v; }
  eat(v) {
    if (this.t[this.i].v === v) { this.i++; return true; }
    return false;
  }
  expect(v) {
    if (!this.eat(v)) throw new Error(`expect ${v}`);
  }

  parse() {
    const node = this.parseExpr();
    if (this.t[this.i].t !== 'eof') throw new Error('trailing');
    return node;
  }

  parseExpr() {
    const test = this.parseBinary(0);
    if (this.eat('?')) {
      const cons = this.parseExpr();
      this.expect(':');
      const alt = this.parseExpr();
      return { t: 'ternary', test, cons, alt };
    }
    return test;
  }

  parseBinary(minPrec) {
    let left = this.parseUnary();
    for (;;) {
      const op = this.t[this.i].v;
      const prec = BIN_PREC[op];
      if (!prec || prec < minPrec) break;
      this.i++;
      const right = this.parseBinary(prec + 1);
      left = { t: 'bin', op, left, right };
    }
    return left;
  }

  parseUnary() {
    // 箭头函数：v => …  /  (a,b) => …
    const arrow = this.tryArrow();
    if (arrow) return arrow;
    const op = this.t[this.i].v;
    if (op === '!' || op === '-' || op === '+') {
      this.i++;
      return { t: 'unary', op, arg: this.parseUnary() };
    }
    return this.parsePostfix();
  }

  tryArrow() {
    const save = this.i;
    const params = [];
    if (this.t[this.i].t === 'id') {
      params.push(this.t[this.i].v);
      this.i++;
    } else if (this.peek('(')) {
      this.i++;
      if (!this.peek(')')) {
        for (;;) {
          if (this.t[this.i].t !== 'id') { this.i = save; return null; }
          params.push(this.t[this.i].v);
          this.i++;
          if (this.eat(',')) continue;
          break;
        }
      }
      if (!this.eat(')')) { this.i = save; return null; }
    } else {
      return null;
    }
    if (!this.eat('=>')) { this.i = save; return null; }
    let body;
    let block = false;
    if (this.peek('{')) {
      block = true;
      body = this.parseBlock();
    } else {
      body = this.parseExpr();
    }
    return { t: 'arrow', params, body, block };
  }

  parseBlock() {
    this.expect('{');
    const stmts = [];
    while (this.i < this.t.length && !this.peek('}')) {
      if (this.eat(';')) continue;
      if (this.t[this.i].t === 'id' && this.t[this.i].v === 'return') {
        this.i++;
        stmts.push({ ret: true, expr: this.parseExpr() });
      } else {
        stmts.push({ ret: false, expr: this.parseExpr() });
      }
      this.eat(';');
    }
    this.expect('}');
    return { t: 'block', stmts };
  }

  parsePostfix() {
    let node = this.parsePrimary();
    for (;;) {
      if (this.eat('.')) {
        const id = this.t[this.i];
        if (id.t !== 'id') throw new Error('member');
        this.i++;
        node = { t: 'member', obj: node, prop: id.v, computed: false };
        continue;
      }
      if (this.eat('?.')) {
        const id = this.t[this.i];
        if (id.t !== 'id') throw new Error('member');
        this.i++;
        node = { t: 'member', obj: node, prop: id.v, computed: false,
                 optional: true };
        continue;
      }
      if (this.eat('[')) {
        const prop = this.parseExpr();
        this.expect(']');
        node = { t: 'member', obj: node, prop, computed: true };
        continue;
      }
      if (this.eat('(')) {
        const args = [];
        if (!this.peek(')')) {
          for (;;) {
            args.push(this.parseExpr());
            if (!this.eat(',')) break;
          }
        }
        this.expect(')');
        node = { t: 'call', callee: node, args };
        continue;
      }
      break;
    }
    return node;
  }

  parsePrimary() {
    const tok = this.t[this.i];
    if (tok.t === 'num' || tok.t === 'str') { this.i++; return tok; }
    if (tok.t === 'id') {
      this.i++;
      if (tok.v === 'true') return { t: 'bool', v: true };
      if (tok.v === 'false') return { t: 'bool', v: false };
      if (tok.v === 'null') return { t: 'null' };
      if (tok.v === 'undefined') return { t: 'undef' };
      return { t: 'id', v: tok.v };
    }
    if (this.eat('(')) {
      const node = this.parseExpr();
      this.expect(')');
      return node;
    }
    if (this.eat('[')) {
      const items = [];
      if (!this.peek(']')) {
        for (;;) {
          if (this.eat('...')) items.push({ t: 'spread',
                                            arg: this.parseExpr() });
          else items.push(this.parseExpr());
          if (!this.eat(',')) break;
        }
      }
      this.expect(']');
      return { t: 'arr', items };
    }
    if (this.eat('{')) {
      const props = [];
      if (!this.peek('}')) {
        for (;;) {
          if (this.eat('...')) {
            props.push({ spread: this.parseExpr() });
          } else if (this.eat('[')) {
            const key = this.parseExpr();
            this.expect(']');
            this.expect(':');
            props.push({ key, computed: true, value: this.parseExpr() });
          } else {
            const k = this.t[this.i];
            if (k.t !== 'id' && k.t !== 'str' && k.t !== 'num') {
              throw new Error('object key');
            }
            this.i++;
            if (this.eat(':')) {
              props.push({ key: { t: 'str', v: String(k.v) },
                           value: this.parseExpr() });
            } else {
              props.push({ key: { t: 'str', v: String(k.v) },
                           value: { t: 'id', v: String(k.v) } });
            }
          }
          if (!this.eat(',')) break;
        }
      }
      this.expect('}');
      return { t: 'obj', props };
    }
    throw new Error('primary');
  }
}

const exprCache = new Map();

function parseExpr(src) {
  const key = String(src == null ? '' : src);
  if (exprCache.has(key)) return exprCache.get(key);
  let out = null;
  try {
    const tokens = tokenize(key);
    out = tokens ? new ExprParser(tokens).parse() : null;
  } catch (e) {
    out = null;
  }
  if (exprCache.size > 400) exprCache.clear();
  exprCache.set(key, out);
  return out;
}

// ── 求值器（白名单） ──────────────────────────────────────────────────

const DANGEROUS = new Set(['__proto__', 'prototype', 'constructor']);
const STR_METHODS = new Set([
  'slice', 'substring', 'substr', 'toUpperCase', 'toLowerCase', 'trim',
  'split', 'replace', 'replaceAll', 'indexOf', 'lastIndexOf', 'includes',
  'startsWith', 'endsWith', 'charAt', 'padStart', 'padEnd', 'repeat',
  'match', 'search',
]);
const ARR_METHODS = new Set([
  'map', 'filter', 'forEach', 'find', 'findIndex', 'some', 'every',
  'join', 'slice', 'concat', 'indexOf', 'includes', 'reduce',
  'reduceRight', 'reverse', 'sort', 'at', 'flat',
]);
const NUM_METHODS = new Set(['toFixed', 'toString', 'toPrecision',
                             'toLocaleString']);
const MATH_FNS = ['max', 'min', 'abs', 'round', 'floor', 'ceil', 'pow',
                  'sqrt', 'trunc', 'sign', 'log', 'exp'];

const GLOBALS = {
  Math: Object.fromEntries(MATH_FNS.map((k) => [k, Math[k]])),
  Number, String, Boolean, parseInt, parseFloat, isNaN,
};

//: 模块级依赖收集器。不能放在 Scope 上 —— 表达式在子作用域里读父作用域
//: 的 state 时（例如 {#each} 里读 answers[i]），`this.track` 会是子作用域
//: 的、拿不到父作用域的读取。全局一个"当前收集器"最省事。
let CURRENT_TRACKER = null;

class Scope {
  constructor(parent = null) {
    this.parent = parent;
    this.vars = new Map();
  }

  define(name, value) { this.vars.set(name, value); }

  get(name) {
    if (this.vars.has(name)) {
      const v = this.vars.get(name);
      if (CURRENT_TRACKER && v && v.__cell) CURRENT_TRACKER.add(name);
      return v && v.__cell ? v.value : v;
    }
    if (this.parent) return this.parent.get(name);
    if (Object.prototype.hasOwnProperty.call(GLOBALS, name)) {
      return GLOBALS[name];
    }
    return undefined;
  }
}

function isFn(v) { return Boolean(v && v.__fn); }

function callFn(fn, args) {
  const scope = new Scope(fn.closure);
  fn.params.forEach((p, i) => scope.define(p, args[i]));
  if (!fn.block) return evalNode(fn.body, scope);
  for (const st of fn.body.stmts) {
    const v = evalNode(st.expr, scope);
    if (st.ret) return v;
  }
  return undefined;
}

function allowedMethod(obj, prop) {
  if (DANGEROUS.has(prop)) return false;
  if (typeof obj === 'string') return STR_METHODS.has(prop) ||
    prop === 'length';
  if (Array.isArray(obj)) return ARR_METHODS.has(prop) || prop === 'length';
  if (typeof obj === 'number') return NUM_METHODS.has(prop);
  if (obj === GLOBALS.Math) return true;
  return false;
}

function isCallable(v) { return isFn(v) || typeof v === 'function'; }

function invoke(v, args) {
  return tryCall(v, null, args || []);
}

function tryCall(fn, thisObj, args) {
  if (isFn(fn)) return callFn(fn, args);
  if (typeof fn === 'function') return fn.apply(thisObj, args);
  return undefined;
}

function evalNode(node, scope) {
  if (!node) return undefined;
  switch (node.t) {
    case 'num': case 'str': return node.v;
    case 'bool': return node.v;
    case 'null': return null;
    case 'undef': return undefined;
    case 'id': return scope.get(node.v);
    case 'arr': {
      const out = [];
      for (const it of node.items) {
        if (it.t === 'spread') out.push(...(evalNode(it.arg, scope) || []));
        else out.push(evalNode(it, scope));
      }
      return out;
    }
    case 'obj': {
      const out = {};
      for (const p of node.props) {
        if (p.spread) {
          const v = evalNode(p.spread, scope);
          if (v && typeof v === 'object') {
            for (const k of Object.keys(v)) {
              if (!DANGEROUS.has(k)) out[k] = v[k];
            }
          }
        } else if (p.computed) {
          const k = String(evalNode(p.key, scope));
          if (!DANGEROUS.has(k)) out[k] = evalNode(p.value, scope);
        } else {
          const k = String(evalNode(p.key, scope));
          if (!DANGEROUS.has(k)) out[k] = evalNode(p.value, scope);
        }
      }
      return out;
    }
    case 'unary': {
      const v = evalNode(node.arg, scope);
      return node.op === '!' ? !v : node.op === '-' ? -v : +v;
    }
    case 'bin': {
      const { op } = node;
      if (op === '&&') {
        const l = evalNode(node.left, scope);
        return l ? evalNode(node.right, scope) : l;
      }
      if (op === '||') {
        const l = evalNode(node.left, scope);
        return l || evalNode(node.right, scope);
      }
      const a = evalNode(node.left, scope);
      const b = evalNode(node.right, scope);
      switch (op) {
        case '+': return a + b;
        case '-': return a - b;
        case '*': return a * b;
        case '/': return a / b;
        case '%': return a % b;
        case '===': return a === b;
        case '!==': return a !== b;
        case '==': return a == b;          // eslint-disable-line eqeqeq
        case '!=': return a != b;          // eslint-disable-line eqeqeq
        case '<': return a < b;
        case '<=': return a <= b;
        case '>': return a > b;
        case '>=': return a >= b;
        default: return undefined;
      }
    }
    case 'ternary':
      return evalNode(node.test, scope)
        ? evalNode(node.cons, scope) : evalNode(node.alt, scope);
    case 'arrow':
      return { __fn: true, params: node.params, body: node.body,
               block: node.block, closure: scope };
    case 'block': {
      let v;
      for (const st of node.body ? node.body.stmts : node.stmts) {
        v = evalNode(st.expr, scope);
        if (st.ret) return v;
      }
      return v;
    }
    case 'member': {
      const obj = evalNode(node.obj, scope);
      if (obj == null) return undefined;
      const prop = node.computed ? evalNode(node.prop, scope) : node.prop;
      if (DANGEROUS.has(String(prop))) return undefined;
      // 数组 / 字符串的数字下标（answers[i]、qs[i].o[Number(x)]）。
      if (node.computed && (Array.isArray(obj) || typeof obj === 'string')) {
        const idx = Number(prop);
        if (Number.isInteger(idx) && idx >= 0) return obj[idx];
      }
      if (typeof obj === 'function' || typeof obj === 'object') {
        if (!allowedMethod(obj, String(prop))) {
          // 普通对象（数据）允许读字段；数组/字符串的方法走白名单。
          if (Array.isArray(obj) || typeof obj === 'string'
              || typeof obj === 'number' || obj === Math) {
            return undefined;
          }
        }
      }
      return obj[prop];
    }
    case 'call': {
      const callee = node.callee;
      let thisObj;
      let fn;
      if (callee.t === 'member') {
        thisObj = evalNode(callee.obj, scope);
        const prop = callee.computed
          ? evalNode(callee.prop, scope) : callee.prop;
        if (thisObj == null || DANGEROUS.has(String(prop))) return undefined;
        if (!allowedMethod(thisObj, String(prop))) {
          // 数组 / 字符串 / 数字 / Math 只走白名单；普通对象上的自有函数
          // （GenUI 动作、模型定义的对象方法）允许调用。
          const strict = Array.isArray(thisObj)
            || typeof thisObj === 'string' || typeof thisObj === 'number'
            || thisObj === GLOBALS.Math;
          if (strict || !Object.prototype.hasOwnProperty.call(
            thisObj, String(prop))) return undefined;
        }
        fn = thisObj[prop];
      } else {
        fn = evalNode(callee, scope);
      }
      const args = node.args.map((a) => evalNode(a, scope));
      if (isFn(fn)) return callFn(fn, args);
      if (typeof fn === 'function') {
        // 数组的 map/filter 等回调也要经过解释器。
        const wrapped = args.map((a) => (isFn(a)
          ? (...xs) => callFn(a, xs) : a));
        try { return fn.apply(thisObj, wrapped); } catch (e) { return undefined; }
      }
      return undefined;
    }
    default: return undefined;
  }
}

function evalTracked(node, scope) {
  const deps = new Set();
  const old = CURRENT_TRACKER;
  CURRENT_TRACKER = deps;
  try {
    return { value: evalNode(node, scope), deps };
  } finally {
    CURRENT_TRACKER = old;
  }
}

function truthy(v) { return Boolean(v); }

// ── 组件渲染 ─────────────────────────────────────────────────────────

const RADIUS = {
  none: '0', xs: '2px', sm: '4px', md: '8px', lg: '12px', xl: '16px',
  '2xl': '20px', full: '999px',
};
const SIZE = {
  '2xs': '10px', xs: '11px', sm: '12px', md: '13px', lg: '15px',
  xl: '18px', '2xl': '24px', '3xl': '30px',
};
const COLORS = {
  default: 'var(--fg)', secondary: 'var(--fg-dim)', subtle: 'var(--fg-faint)',
  success: '#2f8f5b', warning: '#b26a12', danger: '#b23a2e',
  info: '#2f6fd0', primary: 'var(--accent)',
};
const BGS = {
  surface: 'var(--bg-paper)', 'surface-secondary': 'var(--card-bg)',
  'surface-tertiary': 'var(--bg)',
};

function cssColor(v, fallback = 'var(--fg)') {
  const s = String(v == null ? '' : v);
  if (!s) return fallback;
  return COLORS[s] || s;
}

function cssBg(v) {
  const s = String(v == null ? '' : v);
  if (!s) return '';
  return BGS[s] || s;
}

function px(n, unit = 4) {
  const v = Number(n);
  return Number.isFinite(v) ? `${v * unit}px` : undefined;
}

function setStyle(el, style) {
  for (const [k, v] of Object.entries(style)) {
    if (v != null && v !== '') el.style[k] = v;
  }
}

function applyBoxStyle(el, attrs, isRow) {
  el.style.display = 'flex';
  el.style.flexDirection = isRow ? 'row' : 'column';
  el.style.minWidth = '0';
  if (attrs.gap != null) el.style.gap = px(attrs.gap) || '';
  if (attrs.padding != null) el.style.padding = px(attrs.padding) || '';
  if (attrs.radius != null) {
    el.style.borderRadius = RADIUS[attrs.radius] || attrs.radius;
  }
  if (attrs.background != null) {
    const bg = cssBg(attrs.background);
    if (bg) el.style.background = bg;
  }
  if (attrs.border === true) {
    el.style.border = '1px solid var(--line)';
  } else if (attrs.border && typeof attrs.border === 'object') {
    el.style.border = `${Number(attrs.border.size) || 1}px solid ` +
      cssColor(attrs.border.color, 'var(--line)');
  }
  if (attrs.align) {
    el.style.alignItems = { start: 'flex-start', center: 'center',
      end: 'flex-end', baseline: 'baseline' }[attrs.align] || attrs.align;
  }
  if (attrs.justify) {
    el.style.justifyContent = { start: 'flex-start', center: 'center',
      between: 'space-between', end: 'flex-end',
      around: 'space-around' }[attrs.justify] || attrs.justify;
  }
  if (attrs.flex != null) el.style.flex = String(attrs.flex);
  if (attrs.width != null) el.style.width = String(attrs.width);
  if (attrs.height != null) el.style.height = String(attrs.height);
}

function stripOffsets(root) {
  root.querySelectorAll('[data-sub],[data-off]').forEach((n) => {
    n.removeAttribute('data-sub');
    n.removeAttribute('data-off');
  });
  return root;
}

function mdSafe(v) {
  return String(v == null ? '' : v)
    .replace(/\\/g, '\\\\')
    .replace(/([*_`[\]#|>~])/g, '\\$1');
}

/** 把同一个容器里「没有 name」的 radio 收编成一组。
 *
 * HTML 里没有 name 的 radio 各成一个组，可以同时选中、也点不掉 —— 模型
 * 常见的写法是直接 `<box><radio>…<radio>…</box>`，用户看到的就是
 * 「两个都打勾」。分组依据是「从 radio 往上找到的第一个含 ≥2 个未归组
 * radio 的祖先」，这样同一个盒里的选项归一组，两个各自包在 <box> 里的
 * 独立问题不会被误并。<radio-group> 里的 radio 渲染时就带了 name，跳过。
 */
function groupLooseRadios(root) {
  if (!root) return;
  const loose = [...root.querySelectorAll('input[type="radio"]')]
    .filter((input) => !input.name);
  if (loose.length < 2) return;

  const buckets = new Map();
  for (const input of loose) {
    let host = input.parentElement;
    while (host) {
      if (loose.filter((x) => host.contains(x)).length >= 2) break;
      host = host.parentElement;
    }
    if (!host) continue;
    let bucket = buckets.get(host);
    if (!bucket) {
      bucket = { name: `w-radio-${Math.random().toString(36).slice(2)}`, inputs: [] };
      buckets.set(host, bucket);
    }
    input.name = bucket.name;
    bucket.inputs.push(input);
  }
  // 收编前可能已经被点出多个勾（当时还各自独立），归一成一个。
  for (const { inputs } of buckets.values()) {
    const checked = inputs.filter((i) => i.checked);
    if (checked.length > 1) {
      checked.slice(0, -1).forEach((i) => { i.checked = false; });
    }
  }
}

class Widget {
  constructor(nodes, ctx) {
    this.nodes = nodes;
    this.ctx = ctx;
    this.scope = new Scope();
    this.effects = [];
    this.root = null;
    this.changed = new Set();
  }

  flush(names) {
    this.walk(this.effects, names);
    // {#if} / {#each} 切分支后可能新插入裸 radio，及时归组，别让它
    // 以「没有 name」的形态存在到下一次渲染。
    groupLooseRadios(this.root);
  }

  walk(effects, names) {
    for (const e of effects) {
      if (e.kind === 'binding') {
        if ([...e.deps].some((n) => names.has(n))) e.apply();
        continue;
      }
      if ([...e.deps].some((n) => names.has(n))) {
        e.update();
      } else {
        this.walk(e.children, names);
      }
    }
  }

  setState(name, value) {
    const cell = this.scope.vars.get(name);
    if (!cell || !cell.__cell) return;
    // setState(old => …) 有两种形态：解释器自己的箭头函数（__fn），
    // 以及它被传进 JS 函数时包装成的普通函数。两种都要按「拿旧值算新值」
    // 处理，否则会把函数本身存进状态，重渲染后控件立刻弹回未选中。
    const next = isFn(value) ? callFn(value, [cell.value])
      : (typeof value === 'function'
        ? tryCall(value, null, [cell.value]) : value);
    if (Object.is(next, cell.value)) return;
    cell.value = next;
    this.flush(new Set([name]));
    // 交互可能让 {#if} 展开/收起，高度会变；翻页模式需要重新量。
    if (this.root) {
      this.root.dispatchEvent(new CustomEvent('acb:rich', { bubbles: true }));
    }
  }

  action(detail) {
    if (!this.root) return;
    this.root.dispatchEvent(new CustomEvent('acb:genui-action',
      { bubbles: true, detail }));
  }

  render() {
    this.scope.define('GenUI', {
      issueNewTurn: (prompt) => this.action({
        kind: 'issueNewTurn',
        prompt: String(prompt == null ? '' : prompt),
      }),
      openUrl: (url) => {
        const u = String(url == null ? '' : url);
        if (/^https?:\/\//i.test(u)) this.action({ kind: 'openUrl', url: u });
      },
      copy: (text) => this.action({
        kind: 'copy', text: String(text == null ? '' : text),
      }),
    });
    const wrapper = document.createElement('div');
    wrapper.className = 'md-widget';
    const body = document.createElement('div');
    body.className = 'md-widget__body';
    const rendered = renderNodes(this.nodes, this.scope, this, false);
    body.append(rendered.frag);
    groupLooseRadios(body);
    this.effects = rendered.effects;
    wrapper.append(body);

    const src = document.createElement('button');
    src.type = 'button';
    src.className = 'md-widget__src';
    src.textContent = t('genui.source');
    src.title = t('genui.sourceTitle');
    // 源码 <pre> **按需创建**：一开始就塞进 DOM 的话，它会被
    // textContent / 搜索 / 批注索引当成正文的一部分。
    let raw = null;
    src.addEventListener('click', () => {
      if (!raw) {
        raw = document.createElement('pre');
        raw.className = 'md-widget__raw';
        raw.textContent = this.ctx.source || '';
        wrapper.append(raw);
      }
      raw.hidden = !raw.hidden;
      src.textContent = raw.hidden ? t('genui.source') : t('genui.sourceHide');
      wrapper.dispatchEvent(new CustomEvent('acb:rich', { bubbles: true }));
    });
    wrapper.append(src);
    this.root = wrapper;
    return wrapper;
  }
}

function renderNodes(nodes, scope, widget, inline) {
  const frag = document.createDocumentFragment();
  const effects = [];
  for (const node of nodes || []) {
    const r = renderNode(node, scope, widget, inline);
    if (!r) continue;
    frag.append(r.frag);
    effects.push(...r.effects);
  }
  return { frag, effects };
}

function renderNode(node, scope, widget, inline) {
  if (!node) return null;
  if (node.type === 'decl') {
    evalDecl(node, scope, widget);
    return { frag: document.createDocumentFragment(), effects: [] };
  }
  if (node.type === 'text') return renderText(node, scope, widget, inline);
  if (node.type === 'if') return renderIf(node, scope, widget);
  if (node.type === 'each') return renderEach(node, scope, widget);
  if (node.type === 'element') {
    return renderElement(node, scope, widget, inline);
  }
  return null;
}

function evalDecl(node, scope, widget) {
  if (!node.names || !node.names.length) return;
  const init = node.init;
  if (node.state) {
    // DIL.useState(expr)：建一个 cell + setter。
    let arg = null;
    if (init && init.t === 'call' && init.callee
        && init.callee.t === 'member' && init.callee.prop === 'useState') {
      arg = init.args && init.args[0];
    } else {
      arg = init;
    }
    const value = arg ? evalNode(arg, scope) : undefined;
    const cell = { __cell: true, value };
    scope.define(node.names[0], cell);
    // setter 用普通函数：调用 setState；在事件处理器里也能用。
    scope.define(node.names[1], (v) => widget.setState(node.names[0], v));
  } else {
    scope.define(node.names[0], init ? evalNode(init, scope) : undefined);
  }
}

function renderText(node, scope, widget, inline) {
  const box = document.createElement(inline ? 'span' : 'div');
  box.className = 'w-text';
  if (inline) box.classList.add('w-text--inline');

  const paint = () => {
    let text = node.template;
    node.exprs.forEach((ex, i) => {
      const v = evalNode(ex, scope);
      text = text.split(`\u0000${i}\u0000`).join(mdSafe(v));
    });
    if (inline) {
      box.innerHTML = widget.ctx.renderInline(text);
    } else {
      box.replaceChildren(widget.ctx.renderMarkdown(text));
    }
    stripOffsets(box);
  };
  const deps = paintDeps(node, scope);
  paint();
  return { frag: box,
           effects: [{ kind: 'binding', deps, apply: paint }] };
}

function paintDeps(node, scope) {
  const deps = new Set();
  const old = CURRENT_TRACKER;
  CURRENT_TRACKER = deps;
  try {
    for (const ex of node.exprs) evalNode(ex, scope);
  } finally {
    CURRENT_TRACKER = old;
  }
  return deps;
}

function renderIf(node, scope, widget) {
  const box = document.createElement('div');
  box.className = 'w-if';
  const effect = { kind: 'if', deps: new Set(), update: null,
                   children: [] };
  for (const b of node.branches) {
    if (!b.test) continue;
    const { deps } = evalTracked(b.test, scope);
    deps.forEach((d) => effect.deps.add(d));
  }
  let current = -1;
  const choose = () => {
    for (let i = 0; i < node.branches.length; i++) {
      const b = node.branches[i];
      if (!b.test || truthy(evalNode(b.test, scope))) return i;
    }
    return -1;
  };
  const paint = () => {
    const idx = choose();
    if (idx === current) return;
    current = idx;
    const r = idx >= 0
      ? renderNodes(node.branches[idx].children, scope, widget, false)
      : { frag: document.createDocumentFragment(), effects: [] };
    box.replaceChildren(r.frag);
    effect.children = r.effects;
  };
  paint();
  effect.update = paint;
  return { frag: box, effects: [effect] };
}

function renderEach(node, scope, widget) {
  const box = document.createElement('div');
  box.className = 'w-each';
  const { deps } = evalTracked(node.expr, scope);
  const effect = { kind: 'each', deps, update: null, children: [] };
  const paint = () => {
    const val = evalNode(node.expr, scope);
    const arr = Array.isArray(val) ? val : [];
    const frag = document.createDocumentFragment();
    const effects = [];
    arr.forEach((item, index) => {
      const child = new Scope(scope);
      child.define(node.item, item);
      if (node.index) child.define(node.index, index);
      const r = renderNodes(node.children, child, widget, false);
      frag.append(r.frag);
      effects.push(...r.effects);
    });
    box.replaceChildren(frag);
    effect.children = effects;
  };
  paint();
  effect.update = paint;
  return { frag: box, effects: [effect] };
}

function evalAttrs(node, scope) {
  const out = {};
  for (const a of node.attrs || []) {
    if (a.value === true) out[a.name] = true;
    else if (typeof a.value === 'string') out[a.name] = a.value;
    else out[a.name] = evalNode(a.value, scope);
  }
  return out;
}

function renderElement(node, scope, widget, inline) {
  const tag = node.tag;
  try {
    const attrs = evalAttrs(node, scope);
    const fn = RENDERERS[tag];
    if (fn) return fn(node, attrs, scope, widget, inline);
    // 未知组件：保留子内容，不报错。
    const box = document.createElement('div');
    box.className = 'w-unknown';
    const r = renderNodes(node.children, scope, widget, false);
    box.append(r.frag);
    return { frag: box, effects: r.effects };
  } catch (e) {
    // 单个组件写坏了，不该让整段回答退回源码；保住子内容。
    console.warn('genui component failed', tag, e);
    const box = document.createElement('div');
    box.className = 'w-unknown';
    try {
      const r = renderNodes(node.children || [], scope, widget, false);
      box.append(r.frag);
      return { frag: box, effects: r.effects };
    } catch (_) {
      return { frag: box, effects: [] };
    }
  }
}

function children(node, scope, widget, inline) {
  return renderNodes(node.children, scope, widget, inline);
}

const ICONS = {
  'arrow-down': 'M8 3v10m0 0l-3-3m3 3l3-3',
  'arrow-down-up': 'M8 3v10m0 0l-3-3m3 3l3-3M3 8h10',
  'arrow-right': 'M3 8h10m0 0l-3-3m3 3l-3 3',
  'check-circle-filled': 'M8 1a7 7 0 100 14A7 7 0 008 1zm3.5 5.5l-4 4-2-2',
  'x-circle': 'M8 1a7 7 0 100 14A7 7 0 008 1zM5.5 5.5l5 5m0-5l-5 5',
  mic: 'M8 2a2 2 0 012 2v4a2 2 0 01-4 0V4a2 2 0 012-2zM4 8a4 4 0 008 0M8 12v2',
  'file-text': 'M4 1h5l3 3v11H4zM9 1v3h3M6 7h4M6 9h4M6 11h4',
  image: 'M2 3h12v10H2zM2 11l3-3 3 3 3-4 3 4',
  brain: 'M6 2a2 2 0 00-2 2 2 2 0 00-1 3 2 2 0 001 3 2 2 0 002 2h1V2zm4 0a2 2 0 012 2 2 2 0 011 3 2 2 0 01-1 3 2 2 0 01-2 2h-1V2z',
  copy: 'M5 2h7v7H5zM3 5v8h7',
  'alert-circle': 'M8 1a7 7 0 100 14A7 7 0 008 1zm0 3v5m0 2v1',
  'chart-column': 'M2 14V8h3v6zm5 0V4h3v10zm5 0V6h3v8z',
  'list-checks': 'M2 4h2m3 0h7M2 8h2m3 0h7M2 12h2m3 0h7',
  video: 'M2 4h9v8H2zM11 6l3-2v8l-3-2',
  'audio-lines': 'M2 8h2l2-4 3 8 2-5 2 1h1',
  'brain-circuit': 'M6 3a2 2 0 00-2 2v6a2 2 0 002 2h4a2 2 0 002-2V5a2 2 0 00-2-2zM8 3V1M6 8h4',
  code: 'M5 4L1 8l4 4M11 4l4 4-4 4',
  wrench: 'M10 2a3 3 0 00-3 4L2 11l3 3 5-5a3 3 0 004-3l-2 2-2-2z',
  microscope: 'M8 2l3 3-4 4-3-3zM3 14h10M6 10h6M8 10v4',
};

function iconSvg(name) {
  const path = ICONS[name] || 'M8 6a2 2 0 100 4 2 2 0 000-4z';
  return `<svg viewBox="0 0 16 16" aria-hidden="true" fill="none" ` +
    `stroke="currentColor" stroke-width="1.4" stroke-linecap="round" ` +
    `stroke-linejoin="round"><path d="${path}"/></svg>`;
}

function makeIcon(attrs) {
  const span = document.createElement('span');
  span.className = 'w-icon';
  const size = SIZE[attrs.size] || attrs.size || '14px';
  span.style.width = size;
  span.style.height = size;
  span.style.color = cssColor(attrs.color);
  span.innerHTML = iconSvg(String(attrs.name || ''));
  return span;
}

const RENDERERS = {
  box(node, attrs, scope, widget) {
    const el = document.createElement('div');
    el.className = 'w-box';
    applyBoxStyle(el, attrs, false);
    // 样本里用 <box size="44px"> 做图标底座：size 在 box 上是正方形边长。
    if (attrs.size != null) {
      const s = SIZE[attrs.size] || String(attrs.size);
      el.style.width = s;
      el.style.height = s;
    }
    const r = children(node, scope, widget, false);
    el.append(r.frag);
    return { frag: el, effects: r.effects };
  },
  row(node, attrs, scope, widget) {
    const el = document.createElement('div');
    el.className = 'w-row';
    applyBoxStyle(el, attrs, true);
    const r = children(node, scope, widget, true);
    el.append(r.frag);
    return { frag: el, effects: r.effects };
  },
  'grid-item'(node, attrs, scope, widget) {
    const el = document.createElement('div');
    el.className = 'w-grid-item';
    el.style.minWidth = '0';
    const r = children(node, scope, widget, false);
    el.append(r.frag);
    return { frag: el, effects: r.effects };
  },
  grid(node, attrs, scope, widget) {
    const el = document.createElement('div');
    el.className = 'w-grid';
    const cols = Number(attrs.columns) || 1;
    el.style.display = 'grid';
    el.style.gridTemplateColumns = `repeat(${cols}, minmax(0, 1fr))`;
    if (attrs.gap != null) el.style.gap = px(attrs.gap) || '';
    const r = children(node, scope, widget, false);
    el.append(r.frag);
    return { frag: el, effects: r.effects };
  },
  spacer() {
    const el = document.createElement('div');
    el.className = 'w-spacer';
    el.style.flex = '1';
    return { frag: el, effects: [] };
  },
  divider(node, attrs) {
    const el = document.createElement('hr');
    el.className = 'w-divider';
    el.style.border = '0';
    el.style.borderTop = `1px solid ${
      attrs.color ? cssColor(attrs.color, 'var(--line)') : 'var(--line)'}`;
    el.style.margin = '2px 0';
    return { frag: el, effects: [] };
  },
  title(node, attrs, scope, widget) {
    const el = document.createElement('div');
    el.className = 'w-title';
    el.style.fontSize = SIZE[attrs.size] || attrs.size || '18px';
    el.style.fontWeight = String(attrs.weight || 600);
    el.style.color = cssColor(attrs.color, 'var(--fg)');
    if (attrs.tabularNums) el.style.fontVariantNumeric = 'tabular-nums';
    const r = children(node, scope, widget, true);
    el.append(r.frag);
    return { frag: el, effects: r.effects };
  },
  text(node, attrs, scope, widget) {
    const el = document.createElement('span');
    el.className = 'w-text-el';
    el.style.fontSize = SIZE[attrs.size] || attrs.size || '';
    el.style.fontWeight = String(attrs.weight || '');
    el.style.color = cssColor(attrs.color, 'inherit');
    const r = children(node, scope, widget, true);
    el.append(r.frag);
    return { frag: el, effects: r.effects };
  },
  caption(node, attrs, scope, widget) {
    const el = document.createElement('div');
    el.className = 'w-caption';
    el.style.color = cssColor(attrs.color, 'var(--fg-dim)');
    el.style.fontSize = SIZE[attrs.size] || '12px';
    const r = children(node, scope, widget, true);
    el.append(r.frag);
    return { frag: el, effects: r.effects };
  },
  badge(node, attrs, scope, widget) {
    const el = document.createElement('span');
    el.className = 'w-badge';
    const color = cssColor(attrs.color, 'var(--fg-dim)');
    el.style.color = color;
    el.style.border = `1px solid ${color}`;
    const r = children(node, scope, widget, true);
    el.append(r.frag);
    return { frag: el, effects: r.effects };
  },
  icon(node, attrs) {
    return { frag: makeIcon(attrs), effects: [] };
  },
  button(node, attrs, scope, widget) {
    const el = document.createElement('button');
    el.type = 'button';
    el.className = 'w-btn';
    if (attrs.block) el.style.width = '100%';
    if (attrs.size) el.style.fontSize = SIZE[attrs.size] || attrs.size;
    if (attrs.variant === 'outline') {
      el.style.background = 'transparent';
      el.style.border = `1px solid ${
        cssColor(attrs.color, 'var(--accent)')}`;
      el.style.color = cssColor(attrs.color, 'var(--accent)');
    } else {
      el.style.background = attrs.color
        ? cssColor(attrs.color, 'var(--accent)') : 'var(--accent)';
      el.style.color = '#fff';
    }
    const handler = attrs.onClick;
    if (isCallable(handler)) {
      el.addEventListener('click', () => {
        try { invoke(handler, []); } catch (e) { console.warn(e); }
      });
    }
    const r = children(node, scope, widget, true);
    el.append(r.frag);
    const effects = r.effects.slice();
    const dAttr = (node.attrs || []).find((a) => a.name === 'disabled');
    if (dAttr) {
      const dyn = dAttr.value !== true && typeof dAttr.value !== 'string';
      el.disabled = dyn ? Boolean(evalNode(dAttr.value, scope))
        : Boolean(dAttr.value);
      if (dyn) {
        const { deps } = evalTracked(dAttr.value, scope);
        effects.push({ kind: 'binding', deps,
                       apply: () => {
                         el.disabled = Boolean(evalNode(dAttr.value, scope));
                       } });
      }
    }
    return { frag: el, effects };
  },
  slider(node, attrs, scope) {
    const el = document.createElement('input');
    el.type = 'range';
    el.className = 'w-slider';
    el.min = attrs.min != null ? String(attrs.min) : '0';
    el.max = attrs.max != null ? String(attrs.max) : '100';
    el.step = attrs.step != null ? String(attrs.step) : '1';
    el.value = attrs.value != null ? String(attrs.value) : el.min;
    const handler = attrs.onChange;
    if (isCallable(handler)) {
      el.addEventListener('input', () => {
        try { invoke(handler, [Number(el.value)]); } catch (e) {
          console.warn(e);
        }
      });
    }
    const valueAttr = (node.attrs || []).find((a) => a.name === 'value');
    const effects = [];
    if (valueAttr && valueAttr.value !== true
        && typeof valueAttr.value !== 'string') {
      const { deps } = evalTracked(valueAttr.value, scope);
      effects.push({ kind: 'binding', deps,
                     apply: () => {
                       if (document.activeElement === el) return;
                       const v = evalNode(valueAttr.value, scope);
                       if (v != null) el.value = String(v);
                     } });
    }
    return { frag: el, effects };
  },
  input(node, attrs, scope) {
    const el = document.createElement('input');
    el.type = attrs.type || 'text';
    el.className = 'w-input';
    if (attrs.placeholder) el.placeholder = String(attrs.placeholder);
    if (attrs.value != null) el.value = String(attrs.value);
    const handler = attrs.onChange;
    if (isCallable(handler)) {
      el.addEventListener('input', () => {
        try { invoke(handler, [el.value]); } catch (e) { console.warn(e); }
      });
    }
    const valueAttr = (node.attrs || []).find((a) => a.name === 'value');
    const effects = [];
    if (valueAttr && valueAttr.value !== true
        && typeof valueAttr.value !== 'string') {
      const { deps } = evalTracked(valueAttr.value, scope);
      effects.push({ kind: 'binding', deps,
                     apply: () => {
                       if (document.activeElement === el) return;
                       const v = evalNode(valueAttr.value, scope);
                       el.value = v == null ? '' : String(v);
                     } });
    }
    return { frag: el, effects };
  },
  textarea(node, attrs, scope) {
    const el = document.createElement('textarea');
    el.className = 'w-input w-textarea';
    el.rows = 2;
    if (attrs.placeholder) el.placeholder = String(attrs.placeholder);
    if (attrs.value != null) el.value = String(attrs.value);
    const handler = attrs.onChange;
    if (isCallable(handler)) {
      el.addEventListener('input', () => {
        try { invoke(handler, [el.value]); } catch (e) { console.warn(e); }
      });
    }
    const valueAttr = (node.attrs || []).find((a) => a.name === 'value');
    const effects = [];
    if (valueAttr && valueAttr.value !== true
        && typeof valueAttr.value !== 'string') {
      const { deps } = evalTracked(valueAttr.value, scope);
      effects.push({ kind: 'binding', deps,
                     apply: () => {
                       if (document.activeElement === el) return;
                       const v = evalNode(valueAttr.value, scope);
                       el.value = v == null ? '' : String(v);
                     } });
    }
    return { frag: el, effects };
  },
  'radio-group'(node, attrs, scope, widget) {
    const el = document.createElement('div');
    el.className = 'w-radio-group';
    el.setAttribute('role', 'radiogroup');
    if (attrs.direction === 'col') el.style.flexDirection = 'column';

    // 组上下文：组内**任意层级**的 <radio>（直接子节点、<row> 里、
    // {#each} 展开出来的）都通过 widget.radioGroup 拿到同一个 name。
    // 早先只认直接子节点，模型只要多包一层容器，每个 radio 就成了没有
    // name 的独立单选 —— 浏览器里能同时选中，而且点不掉。
    const group = {
      name: `w-radio-${Math.random().toString(36).slice(2)}`,
      value: attrs.value,
      handler: attrs.onChange,
      radios: [],
    };
    const prev = widget ? widget.radioGroup : null;
    if (widget) widget.radioGroup = group;
    let rendered;
    try {
      rendered = renderNodes(node.children || [], scope, widget, false);
    } finally {
      if (widget) widget.radioGroup = prev;
    }
    el.append(rendered.frag);

    const valueAttr = (node.attrs || []).find((a) => a.name === 'value');
    const effects = rendered.effects;
    if (valueAttr && valueAttr.value !== true
        && typeof valueAttr.value !== 'string') {
      const { deps } = evalTracked(valueAttr.value, scope);
      effects.push({ kind: 'binding', deps,
                     apply: () => {
                       const v = evalNode(valueAttr.value, scope);
                       for (const r of group.radios) {
                         r.input.checked = r.value === String(v);
                       }
                     } });
    }
    return { frag: el, effects };
  },
  radio(node, attrs, scope, widget) {
    // <radio> 的两种归宿：
    //   · 在 <radio-group> 里 → 加入该组，与其他选项互斥，触发组的 onChange；
    //   · 裸放在 <box>/<row> 里 → 先按普通控件渲染，随后由 groupLooseRadios()
    //     把同一容器里的兄弟 radio 收编成一组，至少保证原生单选行为。
    const lab = document.createElement('label');
    lab.className = 'w-radio';
    const input = document.createElement('input');
    input.type = 'radio';
    if (attrs.value != null) input.value = String(attrs.value);

    const group = widget ? widget.radioGroup : null;
    if (group) {
      input.name = group.name;
      input.checked = String(input.value) === String(group.value);
      group.radios.push({ input, value: input.value });
      input.addEventListener('change', () => {
        if (!input.checked) return;
        for (const r of group.radios) r.input.checked = r.input === input;
        if (isCallable(group.handler)) {
          try { invoke(group.handler, [input.value]); } catch (e) {
            console.warn(e);
          }
        }
      });
    } else if (isCallable(attrs.onChange)) {
      input.addEventListener('change', () => {
        if (!input.checked) return;
        try { invoke(attrs.onChange, [input.value]); } catch (e) {
          console.warn(e);
        }
      });
    }

    const r = children(node, scope, widget, true);
    lab.append(input, r.frag);
    return { frag: lab, effects: r.effects };
  },
  'segmented-control'(node, attrs, scope) {
    const el = document.createElement('div');
    el.className = 'w-segmented';
    const options = Array.isArray(attrs.options) ? attrs.options : [];
    const handler = attrs.onChange;
    const buttons = [];
    for (const opt of options) {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'w-segmented__item';
      b.textContent = String(opt && opt.label != null ? opt.label : '');
      const value = opt && opt.value;
      if (String(value) === String(attrs.value)) b.classList.add('is-on');
      b.addEventListener('click', () => {
        for (const x of buttons) x.b.classList.toggle('is-on', x.b === b);
        if (isCallable(handler)) {
          try { invoke(handler, [value]); } catch (e) { console.warn(e); }
        }
      });
      buttons.push({ b, value });
      el.append(b);
    }
    const valueAttr = (node.attrs || []).find((a) => a.name === 'value');
    const effects = [];
    if (valueAttr && valueAttr.value !== true
        && typeof valueAttr.value !== 'string') {
      const { deps } = evalTracked(valueAttr.value, scope);
      effects.push({ kind: 'binding', deps,
                     apply: () => {
                       const v = String(evalNode(valueAttr.value, scope));
                       for (const x of buttons) {
                         x.b.classList.toggle('is-on', String(x.value) === v);
                       }
                     } });
    }
    return { frag: el, effects };
  },
  AsyncImage(node, attrs) {
    // 图片框和下面的提示分开：提示必须在**框外**，不能占框内高度，
    // 否则 query 一长又会把提示顶出去。
    const wrap = document.createElement('div');
    wrap.className = 'w-image-wrap';
    const el = document.createElement('div');
    el.className = 'w-image';
    const ratio = String(attrs.aspectRatio || '16:9').replace(':', ' / ');
    el.style.aspectRatio = ratio;
    if (attrs.width) wrap.style.width = String(attrs.width);
    if (attrs.maxWidth) wrap.style.maxWidth = String(attrs.maxWidth);
    const src = String(attrs.src || '');

    // data-occ 由服务端按正文顺序写死（见 book/manualimg.py），
    // 前端不自己数第几张 —— 虚拟滚动/局部渲染时计数会错位。
    const occAttr = (node.attrs || []).find((a) => a.name === 'data-occ');
    const occ = occAttr && occAttr.value !== true
      ? String(occAttr.value) : '';

    const detail = () => {
      const block = el.closest('[data-block-id]');
      return {
        query: String(attrs.query || ''),
        occurrence: Number(occ),
        el,
        blockId: block ? block.getAttribute('data-block-id') : '',
      };
    };

    // 右键换图：和「补图」走同一个事件。cancelable 是为了让 main.js
    // 在**不是导入书**时不 preventDefault，浏览器菜单照常弹出。
    const onReplace = (ev) => {
      const custom = new CustomEvent('acb:fill-image',
        { cancelable: true, detail: detail() });
      if (!document.dispatchEvent(custom)) ev.preventDefault();
    };

    // 不再放按钮：按钮会被 query 文字顶出固定高度的框。提示改到
    // 框**外面**的下方，右键就是唯一入口。
    const hint = () => {
      const h = document.createElement('div');
      h.className = 'w-image__hint';
      h.textContent = t('import.imageHint');
      return h;
    };

    if (/^\/media\//.test(src)) {
      const img = document.createElement('img');
      img.src = src;
      img.alt = String(attrs.query || '');
      img.loading = 'lazy';
      img.tabIndex = 0;
      img.setAttribute('role', 'button');
      img.title = t('reader.imageCaption');
      // 和正文里的图一样：点一下收进页边栏看原图（main.js 监听后调
      // rail.openCard）。事件里带上当前位置的 block_id 和 occurrence，
      // 同一段里的多张图才能各自成卡、不互相顶掉。
      const openCard = () => {
        const d = detail();
        document.dispatchEvent(new CustomEvent('acb:open-image-card', {
          detail: {
            src,
            query: d.query,
            occurrence: occ,
            blockId: d.blockId,
            el: wrap,
          },
        }));
      };
      img.addEventListener('click', openCard);
      img.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter' || ev.key === ' ') {
          ev.preventDefault();
          openCard();
        }
      });
      el.append(img);
      // 只对**手动补过的图**开放换图：补图文件名是 manual-*，后端
      // 按 sidecar 覆盖；正文本来就有的 src 不会走补图通道。
      if (occ !== '' && /^\/media\/[^/]+\/manual-/.test(src)) {
        el.classList.add('w-image--replaceable');
        // 监听器挂在 wrapper 上：右键图片框或下面的提示都能触发。
        wrap.addEventListener('contextmenu', onReplace);
        wrap.append(el, hint());
      } else {
        wrap.append(el);
      }
    } else {
      const ic = makeIcon({ name: 'image', size: 'xl',
                            color: 'var(--fg-faint)' });
      const q = document.createElement('div');
      q.className = 'w-image__query';
      q.textContent = String(attrs.query || '');
      // 框里最多显示三行，完整描述留给悬停提示。
      q.title = q.textContent;
      el.append(ic, q);

      if (occ !== '') {
        el.classList.add('w-image--fillable');
        wrap.append(el, hint());
        wrap.addEventListener('contextmenu', onReplace);
      } else {
        wrap.append(el);
      }
    }
    return { frag: wrap, effects: [] };
  },
  AsyncImageGroup(node, attrs, scope, widget) {
    const el = document.createElement('div');
    el.className = 'w-image-group';
    const r = children(node, scope, widget, false);
    el.append(r.frag);
    return { frag: el, effects: r.effects };
  },
  Chart(node, attrs) {
    const el = document.createElement('div');
    el.className = 'w-chart';
    const data = attrs.content;
    const svg = chartSvg(data);
    if (svg) el.append(svg);
    else {
      const pre = document.createElement('pre');
      pre.textContent = JSON.stringify(data, null, 2);
      el.append(pre);
    }
    return { frag: el, effects: [] };
  },
  CodeBlock(node, attrs, scope, widget) {
    const lang = String(attrs.language || '');
    if (/^mermaid$/i.test(lang) && widget.ctx.richBox) {
      return { frag: widget.ctx.richBox('mermaid', node.raw || '', lang),
               effects: [] };
    }
    const pre = document.createElement('pre');
    pre.className = 'w-code';
    const code = document.createElement('code');
    code.textContent = node.raw || '';
    pre.append(code);
    return { frag: pre, effects: [] };
  },
  Link(node, attrs, scope, widget) {
    const url = String(attrs.url || '');
    const ok = /^https?:\/\//i.test(url);
    const el = document.createElement(ok ? 'a' : 'span');
    el.className = 'w-link';
    if (ok) {
      el.href = url;
      el.target = '_blank';
      el.rel = 'noopener noreferrer';
    }
    if (attrs.title) el.textContent = String(attrs.title);
    else {
      const r = children(node, scope, widget, true);
      el.append(r.frag);
      return { frag: el, effects: r.effects };
    }
    return { frag: el, effects: [] };
  },
  Cite(node, attrs) {
    return cite(node, attrs);
  },
  Entity(node, attrs) {
    return cite(node, attrs);
  },
  FileCite(node, attrs) {
    return cite(node, attrs);
  },
  list(node, attrs, scope, widget) {
    const el = document.createElement('ul');
    el.className = 'w-list';
    const r = children(node, scope, widget, false);
    el.append(r.frag);
    return { frag: el, effects: r.effects };
  },
  'list-item'(node, attrs, scope, widget) {
    const el = document.createElement('li');
    el.className = 'w-list-item';
    const r = children(node, scope, widget, true);
    el.append(r.frag);
    return { frag: el, effects: r.effects };
  },
};

function cite(node, attrs) {
  const el = document.createElement('span');
  el.className = 'w-cite';
  const text = attrs.title || attrs.name || attrs.text || attrs.value
    || attrs.url || '';
  if (text) {
    el.textContent = String(text);
    return { frag: el, effects: [] };
  }
  // Cite / FileCite 只有内部 refs / ref_id，读者看不懂那串 id —— 给一个
  // 小号「来源」上标；原文仍在「源码」开关里。
  el.classList.add('w-cite--ref');
  el.textContent = t('genui.cite');
  el.title = t('genui.citeTitle');
  return { frag: el, effects: [] };
}

// ── 图表：最小 SVG ────────────────────────────────────────────────────

function chartSvg(content) {
  if (!content || typeof content !== 'object') return null;
  const type = String(content.chartType || 'line').toLowerCase();
  const meta = content.meta || {};
  const data = Array.isArray(content.data) ? content.data : [];
  const series = Array.isArray(content.series) ? content.series : [];
  const xKey = String(content.xKey || '');
  if (!data.length || !series.length) return null;

  const W = 340;
  const H = 190;
  const P = { l: 38, r: 12, t: 26, b: 30 };
  const iw = W - P.l - P.r;
  const ih = H - P.t - P.b;
  const vals = [];
  for (const row of data) {
    for (const s of series) {
      const n = Number(row[s.dataKey]);
      if (Number.isFinite(n)) vals.push(n);
    }
  }
  if (!vals.length) return null;
  let min = Math.min(...vals);
  let max = Math.max(...vals);
  if (min > 0) min = 0;
  if (max === min) max = min + 1;

  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
  svg.setAttribute('role', 'img');
  svg.setAttribute('class', 'w-chart__svg');
  const add = (tag, props) => {
    const el = document.createElementNS(ns, tag);
    for (const [k, v] of Object.entries(props)) el.setAttribute(k, v);
    svg.append(el);
    return el;
  };
  add('rect', { x: 0, y: 0, width: W, height: H,
                fill: 'var(--card-bg)', rx: 6 });
  if (meta.title) {
    add('text', { x: P.l, y: 17, 'font-size': 11,
                  fill: 'var(--fg)', 'font-weight': 600 })
      .textContent = String(meta.title);
  }
  add('line', { x1: P.l, y1: H - P.b, x2: W - P.r, y2: H - P.b,
                stroke: 'var(--line)' });
  add('line', { x1: P.l, y1: P.t, x2: P.l, y2: H - P.b,
                stroke: 'var(--line)' });

  const xAt = (i) => data.length === 1
    ? P.l + iw / 2 : P.l + (i / (data.length - 1)) * iw;
  const yAt = (v) => P.t + ih - ((v - min) / (max - min)) * ih;
  const palette = ['#8a6d3b', '#2f8f5b', '#b06a4a', '#2f6fd0', '#a07cc0'];

  if (type === 'bar') {
    const bw = Math.max(3, (iw / data.length) * 0.6 / Math.max(1, series.length));
    data.forEach((row, i) => {
      series.forEach((s, si) => {
        const v = Number(row[s.dataKey]);
        if (!Number.isFinite(v)) return;
        const x = P.l + (i + 0.2) * (iw / data.length)
          + si * bw;
        const y = yAt(v);
        add('rect', { x, y, width: bw, height: Math.max(1, H - P.b - y),
                      fill: palette[si % palette.length], rx: 2 });
      });
    });
  } else if (type === 'pie') {
    const first = series[0];
    const total = data.reduce((a, row) => a + (Number(row[first.dataKey]) || 0), 0) || 1;
    let angle = -Math.PI / 2;
    const cx = W / 2;
    const cy = P.t + ih / 2;
    const r = Math.min(iw, ih) / 2 - 4;
    data.forEach((row, i) => {
      const v = Number(row[first.dataKey]) || 0;
      const a = (v / total) * Math.PI * 2;
      const x1 = cx + r * Math.cos(angle);
      const y1 = cy + r * Math.sin(angle);
      const x2 = cx + r * Math.cos(angle + a);
      const y2 = cy + r * Math.sin(angle + a);
      const large = a > Math.PI ? 1 : 0;
      add('path', { d: `M${cx},${cy} L${x1},${y1} A${r},${r} 0 ${large} 1 ${x2},${y2} Z`,
                    fill: palette[i % palette.length], opacity: 0.85 });
      angle += a;
    });
  } else {
    series.forEach((s, si) => {
      const pts = [];
      data.forEach((row, i) => {
        const v = Number(row[s.dataKey]);
        if (Number.isFinite(v)) pts.push(`${xAt(i)},${yAt(v)}`);
      });
      if (pts.length) {
        add('polyline', { points: pts.join(' '), fill: 'none',
                          stroke: palette[si % palette.length],
                          'stroke-width': 2, 'stroke-linejoin': 'round' });
      }
    });
  }
  // x 轴标签：太多就只画首尾，避免糊成一团。
  if (xKey && data.length) {
    const picks = data.length <= 6 ? data.map((_, i) => i)
      : [0, Math.floor((data.length - 1) / 2), data.length - 1];
    for (const i of picks) {
      add('text', { x: xAt(i), y: H - P.b + 14, 'text-anchor': 'middle',
                    'font-size': 9, fill: 'var(--fg-dim)' })
        .textContent = String(data[i][xKey] == null ? '' : data[i][xKey]);
    }
  }
  return svg;
}

// ── 对外入口 ─────────────────────────────────────────────────────────

/** 把解析结果渲染成 DOM。``ctx`` 由 md.js 提供：
 *  ``{renderMarkdown, renderInline, richBox, source}``。 */
export function renderWidget(parsed, ctx) {
  try {
    const widget = new Widget(parsed.nodes, ctx || {});
    return widget.render();
  } catch (e) {
    console.warn('genui render failed', e);
    return null;
  }
}
