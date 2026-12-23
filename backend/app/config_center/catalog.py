"""模型配置目录：可写模型类型与 provider 的单一事实来源。

`vlm` 仅在数据库 CHECK 中预留，当前代码没有 VLM 调用方，`RESERVED_MODEL_TYPES`
显式拒绝写入（避免「保存了却永远不生效」的假配置）。
"""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ModelTypeDefinition:
    """一类可配置模型的固定属性（provider 由本目录决定，API 只能校验不能乱填）。"""

    model_type: str
    provider: str
    api_key_required: bool
    display_name: str


MODEL_TYPE_DEFINITIONS: dict[str, ModelTypeDefinition] = {
    "llm": ModelTypeDefinition(
        model_type="llm",
        provider="openai_compat",
        api_key_required=True,
        display_name="对话模型（LLM）",
    ),
    "embedding": ModelTypeDefinition(
        model_type="embedding",
        provider="tei",
        api_key_required=False,
        display_name="嵌入模型",
    ),
    "rerank": ModelTypeDefinition(
        model_type="rerank",
        provider="tei",
        api_key_required=False,
        display_name="重排模型",
    ),
}

WRITABLE_MODEL_TYPES: tuple[str, ...] = tuple(MODEL_TYPE_DEFINITIONS)
RESERVED_MODEL_TYPES: frozenset[str] = frozenset({"vlm"})