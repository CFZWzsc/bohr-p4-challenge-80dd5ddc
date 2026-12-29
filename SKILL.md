---
name: source-linked-library-qa-atlas
description: 科研文献库原文回链问答与档案治理工具包：只读解析多格式资料，核验版本有向无环图与副本哈希一致性，输出逐句可回溯的高可信问答及诚实拒答记录。
---

# 科研文献库原文回链问答与档案图谱规程

## 核心接口、产物与契约边界
- **只读输入源**：`/input/case.json`（定义 `case_id`、`output_contract` 及可选 `queries`/`administrative_notes`）、`/input/task.md` 与全量语料子目录；全程严禁修改 `/input` 任何字节（终检须确认 `source_mutation: "none"`）。
- **中间简报与正式交付**：
  - 工作区 `/app/work/`：零截断全量简报 `dossier.md`、按版本隔离去重的逐字句库 `quotes_index.txt`、输入哈希快照 `input_digest_snapshot.json`。
  - 交付区 `/app/output/`：主结果 `result.json`（UTF-8 硬上限 `19,500 B`）、中文治理与问答报告 `qa-stewardship-report.md`、六维清单 `library_manifest.csv`、谱系与隔离台账 `lineage_recovery_ledger.json`、逐字节复核副本目录 `preserved_library/`。
- **契约根键与状态决策**：`case_id`、`status` 及 `output_contract` 声明的全部字段须位于 `result.json` 顶层且容器类型一致。若输入资料可解（含对受损/零字节/无文本扫描件完成规范隔离），`status` 必须按契约枚举取正向完成值（`complete` 或 `success`），禁止无故降级为 `partial` 或附加防御性套话；仅当输入目录缺失或完全为空时标注 `insufficient_input`。
- **三态证据判据**：严格区分 `reported`（必附 `source_id`、`file_path`、`version_id`、`sha256_prefix`、`locator` 与原句 `verbatim_quote`）、`not_reported`（库内确无实证时诚实标注 `epistemic_status: "insufficient_evidence"` 且 `citations: []` 并指明缺证实体）与 `not_applicable`。

## 六维治理、版本仲裁与隔离守则
| 核查维度 | 执行准则 |
|---|---|
| 多载体解析 | 覆盖 `.md/.txt/.bib/.json/.csv/.tsv/.yaml/.html/.docx`（标准库 XML 解析）及异常保护 `.pdf`，`.bib` 保持原样复制 |
| 元数据与标识 | 每项字段记录来源与置信度；校验 ORCID ISO 7064 mod 11-2、DOI 语法与 Trusty URI；严禁输出 `zotero://` 或库外虚构 DOI |
| 重复与别名 | 基于精确 SHA-256 归并重复簇并保留全部原始文件；确定唯一规范活跃项，镜像别名不得充当独立佐证 |
| 防环版本谱系 | 融合管理备注、`Supersedes` 声明与同源版本号构建有向图，同步运行三色深搜与 Kahn 拓扑检环，披露旧版与权威版数值变化 |
| 隔离与恢复 | 损坏、零字节、加密及无文本层扫描件移入 `quarantine_recovery/` 保留原字节并给恢复步骤，绝不捏造标题、作者或正文 |
| 逐字回链 | 所有引文取自原文真实片段，禁填工具诊断文案；优先引用现行权威版，并对无依据提问保持 `citations: []` |

## 四阶段确定性执行流
按顺序执行以下四步，切勿运行零散目录探测或编写临时脚本：

1. **采集与图谱构建（`harvest`）**：
   ```bash
   python3 -B /skills/weekly-skill/scripts/run_skill_safe.py harvest --input /input --work /app/work --output /app/output
   ```
   只读扫描全库并生成 SHA-256 校验副本、`library_manifest.csv`、`lineage_recovery_ledger.json`、零截断 `dossier.md` 及版本隔离的 `quotes_index.txt`；stdout 仅吐出不超过 `2 KB` 的紧凑 JSON 摘要。
2. **并行精读简报与句库**：
   单轮并行读取 `/input/case.json`、`/input/task.md`、`/app/work/dossier.md` 与 `/app/work/quotes_index.txt`，一次性掌握全部元数据、版本差异、隔离项与逐字句段，无需翻阅引擎代码。
3. **分步撰写报告与结构化结果**：
   - 先写入 `/app/output/qa-stewardship-report.md`：汇总六维盘点、副本哈希一致性、重复与防环谱系、隔离恢复方案，以及权威优先且披露旧版草案数值的逐题问答。
   - 再写入 `/app/output/result.json`：原样摘录 `quotes_index.txt` 句段填入 `verbatim_quote`，补全全部契约根键，对缺证问题诚实标注 `insufficient_evidence` 与 `citations: []`。
4. **终审校核与体积收敛（`finalize --autofix`）**：
   ```bash
   python3 -B /skills/weekly-skill/scripts/run_skill_safe.py finalize --input /input --work /app/work --output /app/output --autofix
   ```
   复核 `/input` 哈希零改动、提升误嵌套根键、校准 `status` 枚举、对 `>=0.88` 近似引文执行逐字回贴并将 `result.json` 无损压回 `19,500 B` 内。见 `"ok":true` 即刻停止工具调用并输出简明中文总结。

## 容错入口、离线自检与细则
- **单步直跑与三态兜底**（适用于缺失输入、空对象 `{}` 或本地冒烟测试，始终返回退出码 `0`）：
  ```bash
  python3 -B /skills/weekly-skill/scripts/run_skill_safe.py --case /input/case.json --output /app/output/result.json
  ```
- **内置离线自检**：
  ```bash
  python3 -B /skills/weekly-skill/scripts/run_skill_safe.py --selftest
  ```
- **最小示意（示例说明，非正式结果）**：对含 `v1` 预印本、`v2` 正式版（声明 `Supersedes`）、`.bib` 目录及无据问题的文献包，顺序运行 `harvest` → 撰写报告与 `result.json` → `finalize --autofix`，即可交付 `dag_acyclic: true`、`source_mutation: "none"` 且逐句可回链的完整档案。
- 字段定义、异常恢复清单与标识校验细则见 `references/audit_protocol.md`。
