"""ai-chat-book —— 把 AI 对话渲染成一本可翻阅的书。

不训练模型，只改呈现。四层分层：

    内容层  model.Block / model.SourceSession   导入时生成，不可变
    结构层  model.Section / Book / Library      视图，AI 可整体重算
    标注层  model.Annotation                    用户数据，永不自动重建
    呈现层  web/                                皮肤，可整体换掉

四道可替换的接缝（都是同一个手法：定义内部格式，两边各写适配器）：
    数据来源  sources/      外壳  见 README      呈现  web/      AI 引擎  engine/
"""

__version__ = "0.3.12"
