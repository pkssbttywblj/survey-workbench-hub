# survey-workbench-hub

[English](README_EN.md)

面向科研文献调研的 Agent Skill 仓库。输入研究方向和具体调研问题，自动跑完检索、公开全文下载、分类归档、PDF 解析、Excel/SQLite 建库、研究现状报告撰写以及汇报 PPT 生成。

目前支持 10 个开放学术源自动聚合检索（含国内可直连的 PLOS、DataCite 等），另附 28 个中文与机构库的一键检索入口。闭源文献不做绕墙处理，按条目留存 DOI 和获取通道；是否使用学校/机构权限为可选项，没有授权可直接走文献传递。

> **课题组编程学习网站**：<https://zerocode.xin/login>
>
> **交流群**：1061940027（QQ）
>
> 网站和群里都会持续分享免费的编程与 AI Coding 资料，欢迎进来交流学习；动手能力强的同学后续也有机会和我们团队一起参与实际工程任务。

## 1. 关于项目

这个项目由课题组发起并维护，最初是为了把开题、写基金本子前反复要做的“找论文、下 PDF、重命名、建表、整理研究现状、做组会 PPT”串成一套可复用的流程。具体维护记录可直接看 Git 提交历史，平时有使用问题或合作需求都可以进 QQ 群联系。

写这套 Skill 时我们定了几条基本底线：

- **查不到的信息不瞎填**：影响因子、分区和论文里的具体数值拿不到就留空标「待核实」；闭源文献老实给出 DOI、失败原因和补救方式，不假装已经下下来了。
- **解析与清理口径统一**：涉及文件归类、去重和索引刷新的判断尽量收敛到同一处脚本，避免前后结果打架。
- **尽量给可直接接着用的产物**：每一步落盘具体的目录、索引表、报告或可编辑 PPT，而不是只给几段泛泛的文字建议。

## 2. 快速开始

装好 Skill 后，可以在支持的 Agent 里输入 `/survey-workbench` 触发，也可以直接描述调研主题和问题，例如：

```text
帮我按阶段梳理「无人机气动外形优化」的国内外研究现状，
索引表要覆盖这个主题检索到的全部文献，先下载最相关的 30 篇，
最后给我报告和汇报 PPT。
```

运行后会在当前目录生成 `survey_<主题>/`，主要文件如下：

| 产物 | 路径 |
|---|---|
| 全量候选池（含摘要） | `00_索引/候选池.json`、`候选池.csv` |
| 检索快照（可复现） | `00_索引/检索快照.json`（检索式、各源命中数、digest） |
| 归档文献与资料 | `01_文献/`、`02_开放资料/` |
| 解析正文与表格 | `03_解析全文/md/`、`txt/`、`tables/` |
| 索引库 | `00_索引/索引表.xlsx`（7 张表）+ `library.db` |
| 未获取清单 | `05_报告/未获取资料清单.md`（DOI + 可点链接） |
| 调研报告 | `05_报告/研究现状_<主题>.md` / `.docx` |
| 汇报 PPT | `05_报告/<主题>_汇报.pptx` |

索引表登记的是检索全集：下载过的记为 `P###/O###`，只登记未下载的记为 `I###`（状态=仅索引），
每条都带摘要、DOI 和链接。下载多少不影响索引覆盖。

**主题按概念拆，不按一条长串查**。「贝叶斯优化在固体火箭发动机的应用」是两件事的交集，
要拆成两个概念块，块内列全同义词，块间取交集：

```bash
python <S>/harvest.py --root survey_x \
  --concept "Bayesian optimization|surrogate model|Kriging|代理模型" \
  --concept "solid rocket motor|solid propellant|SRM|-switched reluctance"
```

只写一条长串会出问题：DOAJ 这类严格 AND 的源对
`bayesian optimization solid rocket motor` 返回 0 条；Crossref 这类相关性源会把限定词稀释掉，
前 20 条里有 9 条只是「固体火箭发动机优化」，与贝叶斯无关。

`-` 开头是排除词，`+` 开头强制缩写独立生效。缩写默认要有全称词陪同——SRM 同时是
固体火箭发动机、开关磁阻电机、代理稳健性度量，不加这条会把电机论文收进火箭发动机的库。

**结果是可复现的**。快照记录检索式、时间窗与参数指纹，同参数重复调用直接读候选池、不再发请求；
参数变了会拒绝复用，不会把另一个主题的结果当成你的。要让别人拿到同一份清单：

```bash
python <S>/harvest.py --root survey_x --export baseline.json   # 你这边导出
python <S>/harvest.py --root survey_x --import baseline.json   # 对方导入后建索引
```

基线是自包含 JSON，几百条量级约几百 KB。自己各跑一遍通常也一致，但要对外承诺
「谁跑都一样」，发基线文件才作数。

## 3. 安装与依赖

### 3.1 通过 `npx skills` 安装（推荐）

```bash
npx skills add pkssbttywblj/survey-workbench-hub --list
npx skills add pkssbttywblj/survey-workbench-hub --agent codex --skill survey-workbench --yes --copy
```

### 3.2 Claude Code

```bash
git clone https://github.com/pkssbttywblj/survey-workbench-hub.git ~/ai-skills/survey-workbench-hub
mkdir -p ~/.claude/skills
ln -s ~/ai-skills/survey-workbench-hub/skills/survey-workbench ~/.claude/skills/survey-workbench
```

### 3.3 WorkBuddy / Codex

把 `skills/survey-workbench` 整个文件夹放进对应工具的 skills 目录即可。Windows 下建议用目录联接，后面拉取更新不用手动再拷一份：

```cmd
mklink /J "%USERPROFILE%\.workbuddy\skills\survey-workbench" "C:\ai-skills\survey-workbench-hub\skills\survey-workbench"
```

### 3.4 其他 Agent 与 Python 依赖

手动安装时请保留完整目录（`scripts/`、`references/`、`ppt_skill/` 缺一不可），不要只复制单个 `SKILL.md`。

Python 运行依赖：

```bash
pip install openpyxl pymupdf pdfplumber python-docx beautifulsoup4 python-pptx
# 可选：安装 curl_cffi 可提高部分出版社站点的下载成功率
```

## 4. 技能列表

| 技能 | 状态 | 作用 | 常用触发词 | 说明文档 |
|---|---|---|---|---|
| `survey-workbench` | Beta | 关键词 → 文献库 → 研究现状报告 → 汇报 PPT | 文献调研、建文献库、研究现状、下载论文和公开资料 | [查看详情](skills/survey-workbench/README.md) |

## 5. 仓库结构与参与贡献

```text
skills/survey-workbench/
├── SKILL.md            # 主流程说明
├── scripts/            # 15 个流程脚本（含检索、解析、索引、报告校验与 PPT 交接包）
├── references/         # 写作规范、目录命名、数据源说明、OCR 与跨平台移植指南
├── ppt_skill/          # 内置 CN Academic Spark 中文学术 PPT 引擎（MIT）
├── templates/          # 精读笔记卡片模板
└── evals/              # 评测用例
examples/demo_library/  # 示例调研库产物
assets/                 # 实测展示图与汇报文件
```

如果你打算新增数据源、补全 OCR 后端、调整 PPT 样式或往仓库里加新技能，可以按下面步骤操作：

1. 在 `skills/` 下新建对应技能目录，补齐 `SKILL.md` 及中英文 README；
2. 规则文档放 `references/`，可执行脚本放 `scripts/`；
3. 在上方「技能列表」中补一行记录；
4. 提交前跑一遍 `python scripts/validate_repo.py`，确认中英文目录结构、图片路径和脚本语法全部通过。

## 6. 实测效果展示

下面这组展示产物，是我们在 **WorkBuddy + DeepSeek V4.1 Flash** 环境下加载 `survey-workbench` 后，直接输入以下提示词跑出来的实际结果：

```text
survey-workbench
,请你使用此skill在当前目录下对“无人机气动外形优化”进行调研，调研问题为：（1）找到给出详细几何参数的无人机模型；（2）调研出无人机气动外形优化所用的优化算法；（3）调研出无人机气动外形优化的难点和挑战，请执行
```

其中，**汇报 PPT 部分**基于同一份调研报告与资料库，使用 **Gemini 4 Neon** 按照本 Skill 的 Route D 文献综述规范重新制作了一稿（18 页全原生可编辑矢量，嵌入调研库实测论文原图；对应成品已放入 `assets/`：[下载 PPTX](assets/无人机气动外形优化_汇报.pptx) ｜ [预览 PDF](assets/无人机气动外形优化_汇报.pdf)）。

| 产物 | 预览 |
|---|---|
| Excel 索引表 | ![索引表](assets/索引表.png) |
| Word 调研报告 | ![报告](assets/研究现状_无人机气动外形优化.png) |
| 未获取资料清单 | ![清单](assets/pending-list.png) |
| 规范化目录 | ![目录](assets/directory-tree.png) |
| 汇报 PPT 总览（Gemini 4 Neon 按本 Skill 规范生成） | ![PPT](assets/ppt-overview.png) |
| 多模态读页输入 | ![页面图](assets/page-for-multimodal.png) |
