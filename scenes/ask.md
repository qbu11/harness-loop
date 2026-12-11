---
no: 5
name: 随口问意见
say: 问问 {who} 对这个问题的看法
gist: 快速获取另一个模型的第二视角或排障思路
when: 排障卡壳、权衡细节或需要第二视角时
access: read
exec: true
effort: medium
prefer: agy codex claude gemini
task: 现象与上下文 具体问题
after: 对照真实代码与日志验证后采用
---
请结合当前目录的代码与下方问题，给出简洁、可验证的判断或排查路径。先说结论，再给具体文件/命令依据，并标明“已查证”或“推测”。
