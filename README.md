# code-review-pro V1.3.0

用于本地 Git 仓库的代码审查技能，采用 Agent Skills 的 `SKILL.md` 格式。默认覆盖任意编程语言的 UTF-8 源码，包括无扩展名的脚本。Git 与 Python 脚本负责固定范围、保留快照、筛选、匹配规则、核对覆盖和行号、生成中文 Markdown。你使用的 AI 编程助手负责理解代码、沿关联文件核实影响和触发条件。审查者也可以在终端独立运行脚本并填写结果。

## 安装

完整流程需要 AI 助手可访问目标 Git 仓库并执行本地终端命令。脚本需要 Git 2.31+ 和 Python 3.9+。在 macOS Apple Silicon 上可用 Xcode Command Line Tools 提供的 Git 和 Python 3。先运行 `git --version` 和 `python3 --version` 检查环境。

使用 ZIP 安装时，解压后把整个 `code-review-pro` 文件夹放到对应的用户级技能目录。各目录下应形成 `code-review-pro/SKILL.md`，同级保留 `scripts/`、`rules/` 和 `templates/`。

| 本地工具 | 用户级技能目录 | 加载和调用 |
| --- | --- | --- |
| Codex | `~/.agents/skills/` | 在项目聊天输入 `$code-review-pro`。[官方文档](https://developers.openai.com/codex/skills) |
| Cursor 本地 Agent | `~/.agents/skills/` | 在 Agent 聊天的 `/` 菜单选择 `code-review-pro`。[官方文档](https://cursor.com/docs/skills) |
| Gemini CLI | `~/.agents/skills/` | 用 `/skills list` 确认已加载，再请助手使用 `code-review-pro`。[官方文档](https://github.com/google-gemini/gemini-cli/blob/main/docs/cli/skills.md) |
| Claude Code | `~/.claude/skills/` | 在本地项目中输入 `/code-review-pro`。[官方文档](https://code.claude.com/docs/en/skills) |
| VS Code 的 GitHub Copilot | `~/.copilot/skills/` | 在聊天的 `/` 菜单选择 `code-review-pro`。[官方文档](https://code.visualstudio.com/docs/agents/reference/agent-skills-reference) |

Codex、Cursor 本地 Agent 和 Gemini CLI 可以共用 `~/.agents/skills/code-review-pro/` 里的一份。安装目录是对应客户端官方文档所列的路径。本包在 Apple Silicon Mac 上验证了本地脚本和 Codex 审查工作流，其他客户端的端到端流程待实测。

也可在终端安装。先进入 ZIP 所在目录，再把 `skill_parent` 改成上表中的目录。若目录已有同名技能，命令会提示并保留现有安装。

```sh
skill_parent="$HOME/.agents/skills"
skill_staging="$(mktemp -d "${TMPDIR:-/tmp}/code-review-pro-install.XXXXXX")"
unzip -q /path/to/code-review-pro.zip -d "$skill_staging"
mkdir -p "$skill_parent"
skill_dest="$skill_parent/code-review-pro"
if [ -e "$skill_dest" ] || [ -L "$skill_dest" ]; then
  printf '已有同名技能，请确认现有版本与安装目录\n'
else
  cp -R "$skill_staging/code-review-pro" "$skill_dest"
fi
python3 "$skill_dest/scripts/review.py" --version
```

升级时先备份原技能目录，再替换整套技能。若定制过规则或筛选，把所需改动合并到新版 `config.json` 和规则目录。保留空的 `include` 数组可采用全语言默认范围。安装后可在目标仓库中新开会话确认是否加载。

## 从对话开始审查

加载技能后可以直接用自然语言描述范围。例如：

> 使用 code-review-pro 审查 feature/example 相对 origin/main 的已提交改动。只读审查，生成中文报告并列出覆盖缺口。

也可以指定工作区及目录，或提供分支、作者提交邮箱和带时区的起止日期。使用支持技能但无法访问本地仓库的工具时，可先在本机运行采集命令，再提供审查所需的变更材料。

## Git 范围

| 模式 | 比较 | 适用范围 |
| --- | --- | --- |
| `workspace` | 默认 `combined` 将 HEAD 与最终工作树比较。包含 Git 可见的未跟踪文件，并把暂存和未暂存的净效果合并。 | 当前本地改动。暂存变化若被工作树抵消，可另用 `--view staged` 检查。也可用 `--view unstaged` 查看索引到工作树期间的变更。 |
| `branch` | 默认将唯一 merge base 的树与目标提交的树比较。用 `--strategy direct` 精确比较给定基线和目标树。 | 整个功能分支的净变化，可审查本地可解析且未检出的分支。共同祖先缺失或有多个时需要明确基线。 |
| `author` | 在 `base..head` 的可达提交差集内筛选，省略 base 则使用 head 的本地可达历史。每个提交与第一父提交比较，根提交与空树比较。 | 一人或多人某段时间的实际提交上下文。同一文件在不同提交中分别出现，历史发现可能已经被后续提交修复。 |
| `batch` | 各任务独立执行上述模式，路径相对批量任务 JSON 所在目录，允许绝对路径。 | 跨仓库、分支与作者汇总，采集失败的任务在报告中单列。 |

### 作者筛选

- `--author-email` 按不区分大小写的完整邮箱匹配，优先使用它。`--author-name` 按原样精确匹配 Git 显示名。两个选项均可重复，邮箱和名字联合取并集。显示名可能重名，团队账号需先映射至提交记录。
- 默认读取实际提交中的作者字段与作者时间，提交者可能是另一人。`--mailmap` 显式启用 Git 当前可用的 mailmap，可能使用工作树或本地 Git 配置。日期必须含秒和时区，时间区间为 `[since, until)`。省略某一边界表示该端开放。
- 默认排除多父合并提交。显式使用 `--merges first-parent` 时，取相对第一父提交的变化，并单独汇总。该差异可能包含合入分支其他人的改动和冲突解决。
- 作者模式给出 Git 提交元数据与历史快照。Git 作者字段可由提交者指定。变基、压缩合并、补丁摘取、结对开发和共享账号都可能改变这些记录能说明的范围。分支净 diff 中每行的人员责任无法从作者筛选得出。若需要判断当前分支仍受某个历史问题影响，请另看目标树。

## 命令示例

在同一终端设定技能和临时目录。把 `skill_dir` 改成解压后或已安装的技能目录。每次采集要求一个尚未存在的输出目录，并且位于 Git 工作树和元数据之外。

```sh
skill_dir="/absolute/path/to/code-review-pro"
review_script="$skill_dir/scripts/review.py"
review_tmp="$(mktemp -d "${TMPDIR:-/tmp}/code-review-pro.XXXXXX")"

python3 "$review_script" collect workspace \
  --repo /path/to/monorepo --path apps/salary --path packages/api --out "$review_tmp/local"
python3 "$review_script" collect branch \
  --repo /path/to/monorepo --base origin/main --head feature/example \
  --out "$review_tmp/branch"
python3 "$review_script" collect author \
  --repo /path/to/monorepo --base origin/main --head feature/example \
  --author-email alice@example.com --author-email bob@example.com \
  --since '2026-11-30T00:00:00+08:00' --until '2026-12-07T00:00:00+08:00' \
  --out "$review_tmp/weekly"

batch_file="$skill_dir/templates/batch.example.json"
cp "$batch_file" "$review_tmp/tasks.json"
# 编辑临时 tasks.json 后再运行
python3 "$review_script" collect batch --tasks "$review_tmp/tasks.json" --out "$review_tmp/batch"
```

审查条目可用 `list` 按任务和状态查看。默认每个任务返回 40 项。用 `--limit` 调整数量，用响应中的 `next_offset` 作为下次的 `--offset`。完整清单位于采集目录的 `manifest.json`。

审查与报告流程如下。

```sh
review_run="$review_tmp/local"
python3 "$review_script" list --run "$review_run" --state eligible
# 将 ID 替换为清单中的条目 ID
python3 "$review_script" inspect --run "$review_run" --entry t001-000001
python3 "$review_script" inspect --run "$review_run" --entry t001-000001 --part new --start 1
python3 "$review_script" init-review --run "$review_run" > "$review_tmp/review.json"
# 由 AI 编程助手或审查者填写 review.json，然后执行
python3 "$review_script" validate --run "$review_run" --review "$review_tmp/review.json"
python3 "$review_script" coverage --run "$review_run" --review "$review_tmp/review.json"
python3 "$review_script" report --run "$review_run" --review "$review_tmp/review.json" \
  > "$review_tmp/review-report.md"
```

[结果 Schema](templates/findings.schema.json) 给出字段和类型。`coverage` 数组每项记录 `entry_id`、`status` 和 `note`。问题锚点用 `side: "old"` 或 `"new"`，行号从 1 开始，两端均须位于同一个变更区间。纯重命名等结构变化也可使用允许的文件级定位，使用 `side: "file"` 并省略行号。路径以清单的该侧路径为准。校验使用快照、哈希与 Git hunk，忽略当前检出内容。确定性去重基于条目、侧、路径、类别、规范化标题与重叠行号，优先保留严重程度较高的记录。语义重复由审查者处理。

退出码为 0 时表示命令成功，为 2 时表示输入、运行或验证错误，为 3 时表示采集任务失败或覆盖不完整。退出码 3 仍可提供清单、覆盖结果或中文报告。`coverage` 和 `report` 的 `--allow-partial` 只将已知的不完整覆盖以退出码 0 返回，仍会在内容中标注。问题严重程度不影响退出码。

## 复审

已有同一仓库和分支的上轮清单、快照及填写后的结果 JSON 时，把它们作为新一轮采集的输入。该方式也适用于指定时间范围及分组采集。批量审查时，只传入对应同一批审查对象的上轮结果。

```sh
python3 "$review_script" collect branch --repo /path/to/repo \
  --base <基线> --head <本轮目标> --out "$review_tmp/next" \
  --previous-run /private/previous/run --previous-review /private/previous/review.json
```

`list --run "$review_tmp/next" --previous` 分页提供上轮问题编号、原定位和核实依据。用 `init-review` 初始化后，按相同编号填写 `rechecks` 的 `status` 和 `note`。以本轮固定的目标快照复验，上轮的问题文件可能已经离开本轮 diff。

| 状态 | 使用条件 |
| --- | --- |
| `open` | 当前快照仍有问题。 |
| `fixed` | 找到修复或其他变化，原触发路径已失效。记录相关提交、当前路径或验证结果。 |
| `out_of_scope` | 该问题超出用户本轮指定的范围。写明范围边界。 |
| `unverified` | 当前证据无法判断。说明缺少的材料或无法完成的验证。 |
| `pending` | 尚未复验，由初始化或省略记录产生。 |

若 `open` 的问题也列在本轮 `findings`，可在对应复验记录填入 `"current": {"entry_id": "<本轮条目>", "title": "<本轮问题标题>"}`。下一轮沿用关联后的问题记录。复验结论、文件覆盖率和本轮问题各自统计。未复验或证据不足会使 `coverage` 和 `report` 返回部分完成。已修复的问题不会进入下一轮待复验清单，其他未解决问题随新结果继续带入。

只有上轮 Markdown 时，逐条人工复验并在报告列明结果。跨版本对照时固定目标 SHA、比较基线和验证方式。新清单记录技能版本、配置 JSON 的规范化 SHA-256 和各规则文件的 SHA-256。已有的 V1 清单及结果可继续读取。

## 筛选与规则

自带的 [config.json](config.json) 使用空的 `include`，允许所有 Git 变更路径进入筛选。少见后缀、无扩展名的脚本、配置和文档也可进入审查。默认排除常见的构建目录、依赖、生成文件、锁文件、二进制资源和部分凭证文件。需要收窄范围时，可以使用可重复的 `--path` 参数，按字面指定 Git 根目录下的文件或目录，也可以复制配置，用 `collect <模式> --config 文件` 提供自己的 `include` 和 `exclude`。glob 的 `*`、`?` 和字符组匹配单一目录分段，`**` 匹配任意层。跨目录重命名的任一侧通过路径与文件规则时会纳入。

通过筛选的条目都会匹配通用正确性、安全、性能和团队规则，再按路径和项目依赖叠加专项规则。

- 前端专项覆盖 React、Vue、Umi、Next.js、Taro、JavaScript 和 TypeScript。
- 后端专项覆盖 Java/Kotlin、Go、Python、SQL 和服务端通用场景。Express、NestJS、Fastify 等 Node.js 服务可按对应子包的依赖匹配服务端规则。
- 其他语言使用通用规则。AI 编程助手会结合仓库的实际语言、构建清单、调用方和测试继续审查。

依赖匹配读取每个快照侧最近的有效 `package.json`，适用于多语言 monorepo。路径或框架任一命中即可启用带条件的规则。团队可在 [company.md](rules/company.md) 补充要求，也可以在技能副本的规则目录及配置里增加专项规则。

[Taro 规则](rules/taro.md) 按 `@tarojs/taro`、平台插件等依赖启用，可和 React 或 Vue 规则同时使用。如果 Taro 依赖只声明在 monorepo 根目录，而小程序子项目有独立的 `package.json`，可给 `taro` 规则增加 `"globs": ["apps/miniapp/**"]`，将示例路径换成实际小程序目录。

覆盖率为已登记审查条目数除以通过筛选的条目数。人工跳过、未审查和文件无法采集均留在分母；规则排除单独计数。作者模式按提交和文件组合统计。没有分母时报告明确标记。脚本校验记录完整性和定位，实际阅读、业务判断和二次核实由运行技能的 AI 编程助手或审查者完成。

## 边界与只读行为

- 脚本只访问本地目标，关闭 Git 外部 diff、textconv、工作区 clean/process 过滤器及按需拉取，且禁用 Git 协议。已有引用不足时，先由用户通过平时流程准备本地对象。作者审查和共同祖先范围要求完整历史。分支显式基线可比较浅克隆中已存在的两个提交树。
- 工作区按 Git 可见状态采集。Git 忽略的未跟踪文件及被索引特殊标记隐藏的路径不在默认范围。未暂存移动可表现为删除与未跟踪新增，重命名识别取决于 Git 的相似度、路径可见性与内容。待解决的合并冲突会使工作区采集失败。工作区采集逐文件读取，运行中继续编辑可能得到不同时刻的快照，适合在文本稳定后重跑。
- 快照保存原始 UTF-8 文本，脚本用 Git 的 Myers 文本差异建立坐标，可能与配置了自定义算法或属性的常用 diff 展示不同。通过路径筛选的二进制、非 UTF-8、符号链接、子模块和超限文件会留下覆盖缺口。子模块只查看上层仓库记录的指针变更。默认上限为每侧 512 KiB。规则识别不会执行项目构建、应用、npm 脚本或插件。
- Git 采集不会更新业务代码、索引、分支或远端。不需要 OCR CLI、Node、第三方 Python 包、附加模型 API 或 API Key。使用 AI 编程助手审查时，代码的处理方式取决于所用工具和当前会话的数据设置。临时输出含源码快照，分享时通常只需要交付审阅过的 Markdown 报告。

## 测试

```sh
cd "/absolute/path/to/code-review-pro"
python3 -B -m unittest discover -s tests -v
```

测试使用临时 Git 仓库验证范围、归属、多语言采集、规则匹配、定位与覆盖，清理临时文件后退出。
