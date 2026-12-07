# TD-490 — Windows cross-spawn 依赖安全修复复核

状态：2026-12-07 用户确认按既定顺序复核现有 PR #146；Windows诊断与目标前端门禁通过，审计假绿根因已复现，修复中。
本点推进cross-spawn修复与其审计门禁根因修正，其他依赖升级及新评分真实校准保持原去向。

## 1. 目标与验收

引用 milestone §7.2 TD-490、AGENTS.md §3/§6/§7/§10、前端 frontend/security
工作流。PR #146 为已有 Dependabot 修复，用户明确确认继续复核此单点，
不需要重复询问已确认的安全维护范围。不涉及认证、租户、权限、业务状态机
或 AI 护栏的新决策，不更改锁定的 Node24/pnpm11/Vue/TypeScript 技术栈。

GitHub 开放告警 #6/#8/#9 均定位 frontend/pnpm-lock.yaml 中的开发依赖
cross-spawn 7.0.6：Windows batch command injection、backslash argument
injection、non-plain command injection；最低修复分别为7.1.0/7.1.0/7.1.1。
PR #146 选7.1.2，还修复7.1.0之后Windows PATH批处理 `%~dp0` 定位回归。
本轮不重复演示危险命令或使用真实用户输入；用临时目录的无害标记验证参数。

| 编号 | 验收 |
|---|---|
| CS-A1 | 相对最新main，锁文件只更改cross-spawn版本、制品完整性及ESLint引用，不升级其他依赖，不新增忽略项 |
| CS-A2 | 制品版本、完整性与官方registry相符，检查新增生命周期脚本；不运行上游prepare、不修改项目hooks |
| CS-A3 | 真实Windows临时batch/PATH调用保留含空格、引号、反斜线等参数边界，`%~dp0` 指向batch目录；换行参数按上游协议拒绝，不执行额外命令 |
| CS-A4 | frozen安装、pnpm why/list及与CI同参数审计能核对实际解析；GitHub告警、pnpm审计分开报告，不把0漏洞输出解释为告警已清零 |
| CS-A5 | 本地lint/format/typecheck/build及受影响单测、登录mock E2E通过；完整frontend单测/E2E由PR远端CI验证，不本地重复跑全套 |
| CS-A6 | 独立审查无Blocker/Major，记录进PR和review-log；现有PR更新后CI全绿才能合并，未得到该PR明确合并授权不得合并 |
| CS-A7 | 修正pnpm11审计命令假绿：保留原TD-325单条豁免，旧7.0.6锁真正审计必须非零且检出3项漏洞，新7.1.2锁真正审计为0且这3项消失；CI不再以写配置命令代替扫描 |

## 2. 候选方案

A（选择）：复用PR #146，只接受已锁定的cross-spawn7.1.2，补简报、目标验证
和独立审查，必要时以普通merge同步main，不force push。
优点：改动仅传递依赖，覆盖三项漏洞及Windows回归；保留Dependabot溯源。
成本/风险：新增prepare需核对分发包；Windows cmd转义行为有兼容变化，Linux
CI不能替代Windows目标诊断。只检查不运行prepare，用本地Windows探针补齐。
对spec/design无产品行为影响，不修改产品验收或API。

B（不选）：项目显式加cross-spawn直接依赖或pnpm override，另开替代PR。
优点：可直接控制最低版本；缺点：项目没有直接导入，增加无必要的声明和维护，
与现有修复PR重复。当前ESLint约束接受7.1.2，无需override。

C（拒绝）：忽略三条漏洞、降审计阈值或因为旧CI绿而不修。
优点：少验证；风险：Windows开发/CI处理恶意参数仍可能执行非预期命令，
已有修复版本时没有保留已知漏洞的理由。不得新增忽略或假称纯开发依赖无风险。

## 3. 决策与边界

- 沿用7.1.2，不自主选择其他版本或升ESLint；先核对官方制品integrity。
- 上游新增prepare是包发布/源码开发行为；本地验证安装显式ignore-scripts，
  检查tarball没有preinstall/install/postinstall，不执行husky或修改hooks。
- 当前交付checkout有6份TD-488合并事实文档，保留原样；为现有PR使用独立
  checkout，原E:目录TD-480/487与旧暂存状态不变。TD-488机械合并事实回填
  仅作为本次handoff当前状态同步，不混入其实现代码。
- 安全审计的npm registry数据与GitHub告警来源可能不同；先保留原始输出
  对照再下结论，不修改registry全局配置、不打印任何npm凭据或环境变量。

## 4. 实现顺序与红→绿

1. 红证据：GitHub三条告警对旧7.0.6的范围与修复门槛；保存旧/新registry
   元数据及原PR diff，核对旧锁只有ESLint路径使用该包。
2. 数据层：接受PR现有锁升级，同步最新main；无数据库、API、UI改动。
3. 下载分发tarball到忽略的临时目录、核对SHA512、仅查看文件和源码，不运行
   包脚本；frozen安装ignore-scripts，确认未新增锁漂移、未改hooks。
4. Windows临时探针：比较无害参数往返、PATH目录含空格、batch `%~dp0`，
   command参数分离、换行拒绝、无额外标记文件。测试夹具和临时目录用后清理。
5. 前端门禁与受影响链：ESLint、Prettier、TypeScript、build、API client目标
   测试与admin/campus登录mock E2E；远端负责全量套件。失败先定位，不改业务
   断言洗绿，不重跑TD-488或整个后端基础设施。
6. 更新README/handoff §1/milestone/tech-debt/review-log，独立审查staged差异，
   修复Blocker/Major后只复测受影响目标并聚焦复审。更新现有PR不新开重复PR。

## 5. 测试策略与限制

依赖修复不写镜像锁文件实现的单元测试。临时Windows诊断用于验证实际上游
行为；现有项目用例用于验证登录/鉴权客户端的构建运行链，mock E2E断言登录
跳转、会话Cookie和错误提示，不把页面200当业务成功。无业务数据持久化或
租户查询变化，不额外跑真实PG/Qdrant链，也不调用TEMP模型。

生产SLO、A12、新v7真实judge校准与本点无关。仅报告本点实际通过的检查，
不借Linux绿证明Windows所有边界安全，不据本点宣称M4完成。

## 6. 技术债处置

本点记TD-490的cross-spawn部分；minimatch仍归TD-283，ragas/diskcache归
TD-060。若npm与GitHub审计来源差异仍未解释，不能把本点写成全部7告警清零；
需在TD-490保留来源核对的处置及复查条件。不为此次临时开发依赖新增常驻服务。
任何额外发现先记录实际影响及去向，不扩展为无边界依赖升级。

## 7. 实施中根因修订：pnpm11的ignore是配置写入操作

真实基线审计：官方源不带ignore时旧锁返回1，检出1 critical/2 high，正好是
3项cross-spawn；升级锁返回0，high/critical均0，另有2条moderate仍归TD-283。
但与CI同参数加 `--ignore GHSA-fc5q-39xc-vjpf` 后，旧锁也返回0，输出仅为
“1 new vulnerabilities were ignored”，并写入workspace的auditConfig后退出，
没有执行扫描。此为同版本pnpm11.28.0、同官方源、同锁字节的直接对照，不能
归为数据库延迟或用历史CI绿掩盖。默认本机镜像缺audit endpoint是另一个
环境事实，修复本身不修改全局registry或任何凭据。

补充候选：

- A（选择）：把原TD-325唯一GHSA豁免显式放在pnpm-workspace.yaml的
  auditConfig.ignoreGhsas；security运行普通 `pnpm audit --audit-level high`。
  优点：既有豁免可审查，扫描确实执行，frontend/security共用同一配置，旧
  cross-spawn不能被误豁免；成本是新增配置段，无新豁免/阈值/依赖升级。
- B（不选）：CI先运行ignore写临时配置，再另运行audit。能够扫描，但修改
  发生在CI临时工作区、不体现在版本控制，易再次漏掉第二步，维护较差。
- C（拒绝）：保留旧命令，仅依靠Dependabot告警。不能恢复CI安全门禁。

本修订属于已授权TD-490审计差异的通用根因修复，不改变spec产品行为、不
新增安全豁免，不涉及认证/权限等新高风险业务决策。实现前记录本方案。
验证按红→绿：保留本轮ignore假绿原始输出；旧锁+显式单条豁免+普通audit
必须失败；新锁+同配置+普通audit必须成功。随后复跑受影响静态检查及本点
登录场景，再独立审查工作流、配置、锁和文档；不跑后端或模型。


## 8. 当前实现与验证证据

相对main：除cross-spawn锁点外，新增workspace中原TD-325单条auditConfig，
security只运行普通audit；不改应用代码、API、数据库、AI模型、认证规则或
任何测试断言。已同步main到原Dependabot分支，无force push，无重复PR。

- 官方tarball SHA512与锁文件一致；实际发布包含9个文件，新增prepare=husky，
  无preinstall/install/postinstall。本地frozen安装显式ignore-scripts，未运行
  prepare；正式CI保留原frozen安装策略，没有为上游添加allowBuilds。
- cross-spawn只由ESLint开发链路引入；锁图比较除目标package/snapshot和
  ESLint边外完全一致，Node24.11.0/pnpm11.28.0符合项目约束。
- Windows9场景通过：5种batch命令写法（绝对路径、带引号路径、PATH裸名、
  带引号裸名、尾空格）各保留10类参数，包含空格/空值/引号/反斜线/变量符号/
  元字符；%~dp0指向实际bin目录，无额外标记执行；三种换行被拒绝，命令和
  参数混作一个字符串不能被执行。临时mkdtemp目录在finally校验范围后删除。
- GitHub/官方源对照：旧锁1 critical/2 high/2 moderate，升级锁0 critical/
  0 high/2 moderate；同一已批准豁免显式配置下普通audit仍旧锁返回1、新锁
  返回0。旧--ignore命令返回0且只有写配置消息，故不能作为实际扫描通过。
  本机镜像无audit endpoint，未修改全局配置，仅本次命令指定官方源；CI本来
  使用官方源。官方GHSA确认picomatch仍无修复版本，原TD-325豁免不扩大。
- lint、format、typecheck、build通过；API-client auth目标测试28 passed。
  构建admin单包802.16KB仍有>500KB告警，沿既有TD-189/M6处理，不在此拆包。
- 登录mock首次2worker为5 passed/1 failed，唯一失败在page.goto(/login)
  等待load、尚未进入业务操作；没有改代码/断言/timeout。修复审计配置后以
  1worker复测相同6例，最终6 passed（4.1m），runner退出0。
  串行通过不证明并发稳定；该波动与体积取舍沿TD-189记录，保留失败日志。

证据在忽略目录.zcode/tmp/td490/：package-inspection.json、windows-probe.json、
audit-baseline-official.json、audit-baseline-ci.json、audit-baseline-explicit-config.json、
audit-official.json、audit-fixed-gate.json、install/lint/format/typecheck/build/unit.log、
login-e2e.log及login-e2e-after-audit-fix.log。实际源码包/临时探针在审查后清理，
保留脱敏结果；不将重叠计数相加，不把目标单元与Windows场景混算。

没有重跑TD-488或后端全套，没有读取.env或调用真实模型。受影响全量前端
由更新后PR CI执行。本点目标E2E已退出0，待独立审查和新CI，不标已完成。

## 9. 独立审查（2026-12-08）

首轮0 Blocker / 0 Major / 2 Minor，PASS；表格列外说明和handoff过期下一步均已机械修正，TD-325解除动作同步指向显式配置。无实现变更，不重跑测试或复审。测试证据采用主流程，待更新PR #146的CI，不自动合并。完整记录见review-log。

## 10. PR交付状态（2026-12-08）

实施提交a6154a0已更新现有PR #146；frontend run47861669664全量单元327 passed（124+203）、E2E 193 passed；security run47861669706成功并真正扫描，剩余2 moderate。PR未合并，未获本PR单独合并授权。 本轮仅回填状态，最终head检查以GitHub PR为准；不据此宣布所有依赖告警消失或M4完成。

- **合并交付闭环（2026-12-08）**：2026-12-08用户单独授权后，PR #146以squash合并为5efb5ce1b04d5ea665368f3a3ca84116be89195b；远端Dependabot功能分支已删除。main push frontend run47864589408与security run47864589447均success；GitHub告警#6/#8/#9已fixed，开放告警由7降为4。 沿用既有本地验证/独立审查，不重跑本地或模型。本条及当前状态为合并后回填，随下一评测功能点的文档状态同步入库，禁止直推main；原开发目录业务改动与暂存区保留。
