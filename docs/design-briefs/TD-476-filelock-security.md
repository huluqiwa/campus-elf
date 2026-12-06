# TD-476 — evals filelock 安全修复设计简报

| 项 | 内容 |
|---|---|
| 日期 | 2026-12-06 |
| 状态 | 已完成；PR #145 已 squash 合并为 `4460806`，PR 与 main push CI 全绿 |
| 关联功能点 | TD-476：修复 `evals` 传递依赖 `filelock` 的已知漏洞 |
| 验收引用 | `docs/milestone.md` 的 `M4-DEP-SEC / TD-476`；`AGENTS.md` §3/§6/§7/§10；`.github/workflows/security.yml` 的 evals `pip-audit` 步骤 |

## 1. 目标、现场与根因

修复前 `evals/uv.lock` 锁定 `filelock==4.2.4`。该包由 `ragas → datasets` 和
`huggingface-hub` 传递引入。2026-12-06 在 `evals` 工作目录执行与 CI 相同的
`pip-audit` 命令后，扫描器报告 30 个已知漏洞；其中 29 个的修复版本为 `4.3.0`，
另一项的最低修复版本为 `4.2.12`。因此 `4.2.4` 已无可用豁免空间，`4.3.0`
同时满足全部 30 项的修复要求。

本功能点的目标是让现有 security 工作流恢复通过，并保持 `evals` 的其余依赖
解析结果、Python 版本约束和 CI 忽略项不变。`evals` 是隔离的评估项目，不进入
生产镜像；直接依赖升级仍须通过锁校验、依赖审计、测试和独立审查。

本修复不修改应用代码、不改变 A12 评分口径，也不把漏洞忽略规则当作修复。

验收条件：

- `evals/uv.lock` 只改变 `filelock` 版本及其制品元数据，解析版本不得低于 `4.3.0`；
- 与 security 工作流同参数的 `pip-audit` 退出成功，原 `filelock` 30 项不再出现，且不得新增漏洞忽略项；
- `uv lock --check`、`uv sync --frozen`、evals 全量测试与 `ruff check src tests scripts` 通过；
- 独立审查无 Blocker/Major，审查结论已写入 `docs/review-log.md`；
- PR 的 evals/security CI 全绿，PR 合并后 main push CI 全绿。

## 2. 候选方案

### 方案 A（推荐）：只升级锁文件中的传递依赖

做法：在 `evals` 执行 `uv lock --upgrade-package filelock`，使锁文件选择不低于
`4.3.0` 的安全版本（本次实际解析为 `4.3.3`），不修改 `pyproject.toml` 的直接
依赖声明。

优点：

- 直接消除 30 个已知漏洞，改动面最小。
- 保留上游 `datasets`/`huggingface-hub` 的依赖边界，避免把内部实现包误写成项目 API。
- 后续升级上游包时仍由解析器选择满足约束的新版本。

缺点与风险：

- `filelock` 仍是传递依赖；若未来上游放宽/收窄版本范围，需要再次执行锁升级。
- 需要确认锁文件只发生目标包及其必要元数据变化，避免无关依赖漂移。

### 方案 B：增加 `filelock>=4.3,<5` 直接依赖约束

做法：在 `evals/pyproject.toml` 显式声明 `filelock>=4.3,<5`，再重锁。

优点：未来解析时由项目直接保证最低安全版本。

缺点与风险：项目并不直接导入 `filelock`，直接依赖会扩大声明的维护面，并让
上游包替换锁实现或调整约束时更僵化。仅锁文件已能固定本次修复版本，当前没有
证据要求采用直接依赖。

### 方案 C：增加 pip-audit 漏洞忽略项

做法：沿用 TD-060 的忽略机制，把本次 30 个漏洞 ID 加入 CI 命令。

优点：无需升级包即可让安全检查通过。

缺点与风险：已有适用修复版本，继续运行已知漏洞版本会掩盖真实风险，违反
“有修复版本时不得以忽略规则绕过”的修复原则。本方案拒绝。

## 3. 选择结论

采用方案 A。它用上游可用修复版本解决实际漏洞，同时保持 `evals` 直接依赖
清单最小化。若后续实际测试证明 `filelock 4.3.x` 与现有工具链不兼容，再另写
变更说明评估依赖降级或上游替代方案；不得静默回到 `4.2.4`。

本点不需要修改 `docs/spec.md` 或 `docs/design.md`，因为产品行为和接口契约不变。

## 4. 实现顺序与 TDD 证据

1. **红**：在与 CI 相同的 `evals` 环境中执行 `pip-audit`，保存“30 个漏洞；29 项
   要求 `>=4.3.0`、1 项要求 `>=4.2.12`”的失败证据。
2. **改**：只执行 `uv lock --upgrade-package filelock`，确认锁文件中的唯一目标
   变化为 `filelock 4.2.4 → 4.3.3`，且实际版本满足 `4.3.0` 最低安全门槛。
3. **绿**：执行 `uv lock --check`、`uv sync --frozen`，再用与 CI 完全一致的
   `pip-audit` 参数复扫。原 30 项不得继续出现；既有 TD-060 的两项显式忽略保持
   不变。
4. **回归**：执行 `evals` 全量 `pytest` 与 `ruff check src tests scripts`。当前基线
   为约 422 passed + 1 skipped；最终以本轮实际汇总为准。
5. **文档与审查**：更新本简报、`docs/tech-debt.md`、`docs/review-log.md`、
   `docs/handoff.md` §1 与 `README.md` 当前状态；对 staged diff 做独立审查。

数据、接口和界面层没有改动，本点不涉及数据库迁移、API 或前端。

## 5. 测试策略

- 单元/集成/业务场景：运行 `evals` 全量 pytest，验证依赖升级未破坏评估管线。
- 静态门禁：运行 `ruff check src tests scripts`。
- 依赖安全：运行锁定环境下的 `pip-audit --skip-editable`，保留 TD-060 的两项
  既有豁免，不增加新豁免。
- E2E/性能：不适用；本点不改变服务运行路径，也不声称 A12 或 M4 已达标。

## 6. 预判技术债与处置

| 技术债 | 影响 | 处置 |
|---|---|---|
| `filelock` 仍为传递依赖 | 未来上游解析变化可能再次引入旧版本 | 已在 TD-476 记录；依赖 security 周扫和每次 PR 的 `pip-audit` 持续发现 |
| `evals` 隔离环境与生产依赖不同 | 本修复通过不能外推生产镜像安全 | TD-060 与现有 security 工作流已分别审计 backend/evals；本点不改变隔离边界 |

## 7. 风险与回滚

- 风险：本次实际锁定的 `filelock 4.3.3` 若发生 API 变化，可能影响
  `datasets`/`huggingface-hub` 的本地缓存锁。
- 验证：锁定安装、全量 evals 测试、ruff 和依赖审计必须全部通过。
- 回滚：单独 revert 本 PR 的 lock 与文档变更。回滚会重新暴露已披露漏洞，因此
  必须同步停用相关自动合并并另选安全版本，不能把回滚当作长期修复。

## 8. 实现结果

2026-12-06 在分支 `hotfix/TD-476-filelock-20261206` 上将锁文件中的传递依赖从
`filelock 4.2.4` 升级为 `4.3.3`。锁 diff 只改变 `filelock` 的版本、源码包、
wheel 与哈希，未改 `pyproject.toml`、未增加漏洞忽略项。

验证结果：

- `pip-audit --skip-editable --ignore-vuln PYSEC-2026-2447 --ignore-vuln PYSEC-2026-3046`：
  `No known vulnerabilities found, 4 ignored`；原 30 项不再出现。
- `uv lock --check`：通过。
- `uv sync --frozen`：只将 `filelock==4.2.4` 替换为 `4.3.3`。
- `uv run pytest -o addopts="" -q`：首轮 `423 passed in 10.37s`；审查问题修复后复验
  `423 passed in 8.88s`。
- `uv run ruff check src tests scripts`：`All checks passed!`。

独立复审已完成（0 Blocker / 0 Major / 2 Minor PASS，两项 Minor 已修复）。

## 9. 交付闭环

- PR #145（`fix(evals): upgrade vulnerable filelock dependency (TD-476)`）经用户授权以
  squash 合并为 `4460806`，原分支 `hotfix/TD-476-filelock-20261206` 已删除。
- PR CI：evals run `47557716166` pass 16s，security run `47557716132` pass 40s。
- 合并后 main push CI：evals run `47628697748`，security run `47628697782`
  pass 29s，均全绿。
- TD-476 已完成；该维护点不改变 A12 评分口径，A12 五线仍未达标，M4 不得退出。
