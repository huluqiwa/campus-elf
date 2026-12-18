"""账号删除/撤权域（M5 DEL-01/02/03 + APV-04）。

入口：`app.termination.service` 提供自助提交、管理员撤权提交、审批通过/驳回与
拒绝审计；数据模型在 `app.db.models.termination`，接口在 `app.api.account_terminations`。
"""