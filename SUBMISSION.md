# 作品说明：Source-Linked Library QA Atlas（科研文献库原文回链问答与档案图谱）

## 好任务
科研团队在交接与复盘项目文献库时，面对的往往不是干净的单篇论文，而是横跨 Markdown、PDF、DOCX、BibTeX、CSV 与 JSON 的混杂档案：其中并存预印本与正式出版稿、内容完全一致的交接别名副本、损坏或零字节文档，以及缺少文本层的扫描件。传统通用对话助手在回答此类问题时经常出现三类失真：其一，引用失效草案数值却未指出已被新版覆盖；其二，将同名镜像副本误算作独立佐证，甚至替损坏或空白文件编造作者与 DOI；其三，面对文献库未涵盖的问题强行臆测，导致科研人员无法按记录回溯原文定位。把“六维资料盘点、防环版本谱系、逐字证据回链与诚实缺证拒答”封装为可离线复跑的确定性 Skill，能够让团队直接区分哪些结论已有权威原文支撑、哪些旧版数值已被更新、哪些问题仍需补查资料。

## 好作品
本作品以轻量零外部硬依赖的面向对象架构构建（`scripts/run_skill_safe.py` 调度 `scripts/qa_atlas_engine/` 下五个职责分离的模块：`models.py`、`corpus_harvester.py`、`version_dag_guard.py`、`quote_backlink_engine.py` 与 `answer_verifier.py`），形成四阶段确定性工作流：

1. **多载体只读采集与标识核验（`corpus_harvester.py`）**：启动前先对 `/input` 全部文件计算 SHA-256 基线快照；采用标准库 `zipfile + xml.etree.ElementTree` 解析 DOCX 正文、表格、批注与 `core.xml`，采用 `try/except ImportError` 保护的 `fitz`/`pypdf` 及二进制流探测精准区分健康 PDF、损坏文件、零字节文件、加密文件与无文本扫描件；对每项元数据标注来源与置信度，并执行 ORCID ISO 7064 MOD 11-2 校验位、DOI 语法与 Trusty URI 格式核查；将全部原始文件逐字节拷贝至 `/app/output/preserved_library/` 逻辑分桶并复验 SHA-256。
2. **重复聚类与双算法防环谱系（`version_dag_guard.py`）**：基于精确 SHA-256 归并重复簇并结合 `administrative_notes` 识别别名映射（保留全部文件、确立唯一规范活跃项）；整合管理说明、`Supersedes` 声明与同源版本号构建有向演进图，同步运行三色深度优先搜索与 Kahn 拓扑排序检测版本环路，并自动比对被取代草案与权威终版之间的数值与单位变动。
3. **版本隔离引文索引与三态检索（`quote_backlink_engine.py`）**：在去重同文件及字节相同别名句段的同时，严格隔离不同版本引文，确保旧版数值可被独立追溯；检索阶段实施权威版优先排序、旧版差异自动挂接以及高区分度实体缺证拦截，区分 `reported`、`not_reported` 与 `not_applicable` 三态。
4. **零截断简报与自动化终审（`answer_verifier.py`）**：输出零截断 `/app/work/dossier.md` 与 `/app/work/quotes_index.txt` 供推理阶段一次性精读；交付前由 `finalize --autofix` 复核 `/input` 零改动（`source_mutation: "none"`）、校准契约根键与合法 `status` 枚举、对 `>=0.88` 近似引文实施原句回贴、拦截隔离诊断文本冒充引文或虚构库外 DOI，并在不丢失契约键与引文的前提下将 `result.json` 无损收敛至 `19,500 B` 以内。

**适用条件与边界**：纯离线 Python 3.10+ 环境即可运行，无需网络、不读写外部私有文献库账号，也不替无文本扫描件或损坏二进制做猜测性补全；遇到缺失输入、空目录或损坏 `case.json` 时以退出码 `0` 交付诚实降级结果。

## 好效果
- **工程可复核性**：所有产出均附带逐文件 SHA-256 前缀、POSIX 权限、来源置信度、版本拓扑结论与逐字句段坐标，任何复核者均可依据 `library_manifest.csv`、`lineage_recovery_ledger.json` 与 `result.json` 独立回查原始文档。
- **离线验证表现**：通过 `--selftest` 及正常/缺失/空对象三态离线测试验证：在混合多版本、字节别名、损坏/零字节/扫描 PDF 与可答/不可答混合工单上，均稳定实现 `source_mutation: "none"`、权威版优先回答并披露旧版变动、无据问题诚实输出 `insufficient_evidence` 且 `citations: []`，同时将单次命令 stdout 控制在 `2 KB` 内、`result.json` 控制在 `19.5 KB` 内；正式评测对照分值统一由平台运行固定案例后客观产出，本文不预估或虚构基准分数。
