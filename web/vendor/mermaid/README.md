# Mermaid（内置）

- 版本：**12.2.0**（`mermaid.min.js` 的 SHA256 前缀 `a8a6a6f805b074a8`）
- 来源：npm 包 `mermaid@12.2.0`，经 npmmirror 镜像下载
  （`registry.npmmirror.com/mermaid/-/mermaid-12.2.0.tgz` → `package/dist/mermaid.min.js`）
- 许可证：MIT，见同目录 `LICENSE`
- 引入原因：Recto 的 AI 回答里可以出现 ```mermaid 围栏；离线应用不能走 CDN，
  所以渲染器必须随安装包分发。
- 加载方式：按需。只有正文里真的出现 Mermaid 块时，`web/js/md.js` 才动态
  插入 `<script src="/vendor/mermaid/mermaid.min.js">`，并初始化：
  `securityLevel: 'strict'`、`htmlLabels: false`、`theme: 'neutral'`。
- 升级时：替换本目录的 `mermaid.min.js` 与 `LICENSE`，更新上面的版本号和
  哈希前缀，然后跑 `tools/frontend_check.py` 与 `tools/live_ui_check.py`。
