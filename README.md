# IMA Interface Automation

用 Python 在腾讯 ima 中建文件夹、上传文档、等待解析并提问。适合需要批量处理文档、核对回答引用和中断后续跑的个人工作流。

**Python 3.10+ · Node.js 18+ · MIT · 非官方项目**

## 为什么要检查引用

假设一个知识库里有两份同名手册。即使问答会话指定了其中一个文件夹，回答也可能引用另一份手册。本工具把返回的文件 ID 与本次上传记录比对。出现夹外引用时停止，没有引用时标记为缺少证据。引用检查无法证明检索过程完全隔离。

## 先离线试用

在仓库根目录运行以下命令。测试使用合成数据，无需账号。

```sh
python -m pip install -r scripts/requirements.txt
python -m unittest discover -s scripts/tests -v
python scripts/ima_automation.py --help
```

## 连接自己的知识库

官方接口用于上传和回读。请从 [ima 官方页面](https://ima.qq.com/agent-interface) 获取并配置官方技能，将其目录放在 `vendor/ima-skill/` 下，确保包含 `ima_api.cjs` 及 `knowledge-base/scripts/` 下的预检和上传工具。开发时使用的版本为 1.1.10，官方包单独分发。

建夹及问答依赖客户端 5.24.4 上观察到的内部接口，版本变化可能导致失效。官方 API Key 不能单独完成这些操作。需要自己账号的有效本地会话样本，公开版不含账号、抓包或自动续期功能。请将样本按配置放在仓库外，仅在本机使用。

把 `examples/config.example.json` 复制到仓库外的 `../private/config.json`，填写知识库名称和样本路径。确认账号可使用的模型后更新配置。准备测试文档及 UTF-8 问题文件，再按顺序执行。

```sh
python scripts/ima_automation.py --config ../private/config.json doctor
python scripts/ima_automation.py --config ../private/config.json discover
python scripts/ima_automation.py --config ../private/config.json models
python scripts/ima_automation.py --config ../private/config.json --run ../private/demo folder --name demo
python scripts/ima_automation.py --config ../private/config.json --run ../private/demo upload --file ../private/manual.pdf
python scripts/ima_automation.py --config ../private/config.json --run ../private/demo wait-parsed
python scripts/ima_automation.py --config ../private/config.json --run ../private/demo ask --label summary --prompt-file ../private/question.txt
```

## 如何判断成功

| 阶段 | 检查 |
| --- | --- |
| 建夹 | 通过官方接口回读文件夹 |
| 解析 | 每个目标文件状态为 2，进度为 100 |
| 问答 | SSE 收到成功的 COMPLETED 事件，断流不会被当成完成 |
| 续跑 | 同一任务复用运行目录。提问状态不明时先核对历史，以免重复发送 |

回答和执行记录保存在运行目录。不同任务使用不同目录。结构化三列表格的 Word 导出可通过 Python 函数 `export_docx` 调用，示例见 [DocxTests](scripts/tests/test_automation.py)。普通问答命令只保存结果，不自动生成 Word。

欢迎提交包含客户端版本、脱敏错误和最小合成样例的 Issue。请勿附上任何会话文件或真实文档。
